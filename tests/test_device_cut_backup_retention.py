"""Retention contract at the switch integration seam; only test-owned databases."""
from contextlib import closing
import json
import os
import sqlite3

import pytest

from config import paths
from storage import backups, device_cutover as cut
from tests.test_state_backups import _completed_sqlite_backup


def _main(path, phase):
    with closing(sqlite3.connect(path)) as db:
        db.execute('CREATE TABLE state_meta(key TEXT, value_json TEXT)')
        db.execute('CREATE TABLE alembic_version(version_num TEXT)')
        db.execute("INSERT INTO alembic_version VALUES ('fixture_cut')")
        from sqlalchemy.dialects.sqlite import dialect
        from sqlalchemy.schema import CreateTable
        from storage.models import metadata
        for table in cut.MAIN_TABLES:
            db.execute(str(CreateTable(metadata.tables[table]).compile(dialect=dialect())))
            db.execute(f'ALTER TABLE {table} RENAME TO {cut.PREFIX}{table}')
        if phase:
            info = path.stat()
            db.execute('INSERT INTO state_meta VALUES (?,?)', (cut.PHASE_KEY, json.dumps(dict(
                main_file=[info.st_dev, info.st_ino], cut='a'*32, phase=phase, file=None,
                stage_id=[1, 2], manifest='b'*64))))
        db.commit()


def test_master_retains_newest_copy_even_with_a_paired_receipt(tmp_path, monkeypatch):
    # Exercise the real release predicate through the count pass: no mock of
    # the opener, selector, proof, retention limit or candidate classifier.
    import builtins
    from core import device_channel_release

    original_import = builtins.__import__
    def forbid_switch_import(name, globals=None, locals=None, fromlist=(), level=0):
        if (name, tuple(fromlist or ())) in [('storage.db', ('RegistryBinding',)),
                                               ('storage.device_cutover', ('require_completed_main',))]:
            pytest.fail('OFF tried to import switched proof tools')
        return original_import(name, globals, locals, fromlist, level)
    monkeypatch.setattr(builtins, '__import__', forbid_switch_import)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', False)
    live = tmp_path / 'vibe.sqlite'
    monkeypatch.setattr(paths, 'get_sqlite_state_path', lambda: live)
    _main(live, 'paired')
    root = live.parent / 'backups'
    root.mkdir()
    newest = _completed_sqlite_backup(root, 1)
    assert backups.prune_sqlite_startup_backups(live) == 'ok'
    assert (newest / 'vibe.sqlite').read_bytes() == b'upgrade copy'


@pytest.fixture
def selected(tmp_path, monkeypatch, request):
    physical = tmp_path/'physical-login'
    physical.mkdir()
    login = physical
    if getattr(request, 'param', None) == 'alias':
        login = tmp_path/'login'
        try:
            login.symlink_to(physical, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f'login symlink unavailable: {exc}')
    home = login/'.avibe'
    live = home/'state'/'vibe.sqlite'
    root = live.parent/'backups'
    root.mkdir(parents=True)
    monkeypatch.setattr(paths, 'get_vibe_remote_dir', lambda: home)
    opens = []

    class Binding:
        def __init__(self, path):
            assert path == live
            self.path = path.resolve()
            self.identity = backups._database_identity(path)

        def open_writer(self, connect, *, allow_create, timeout):
            assert allow_create is False
            opens.append(self.path)
            return connect(self.path.as_uri() + '?mode=rw', uri=True, timeout=timeout)

        def check(self):
            assert backups._database_identity(self.path) == self.identity

    def fixture_proof(db):
        # Fixture graph stamp only. The switch must use its graph-aware
        # require_completed_main, not read a test label or use this proof.
        assert db.in_transaction and db.execute('PRAGMA query_only').fetchone() == (1,)
        r = cut._phase(db)
        cut._require(r['phase'] == 'paired' and r['main_file'] == backups._database_identity(live))
        cut._require(db.execute('SELECT version_num FROM alembic_version').fetchall() == [('fixture_cut',)])
        cut._main_names(db)

    monkeypatch.setattr(backups, '_retention_proof_tools', lambda: (Binding, fixture_proof))
    return live, root, opens


@pytest.mark.parametrize('state', ['missing', 'unreadable', 'restored', 'wrong-inode', 'main', 'sealed', 'wrong-stamp', 'paired'])
def test_wake_rechecks_selected_main_without_health(selected, state):
    live, root, opens = selected
    point = _completed_sqlite_backup(root, 1)
    _main(live, 'paired' if state not in ('main', 'sealed') else state)
    if state in ('wrong-inode', 'restored'):
        replacement = live.with_suffix('.other')
        if state == 'wrong-inode':
            replacement.write_bytes(live.read_bytes())  # still names prior main inode
        else:
            _main(replacement, None)
        os.replace(replacement, live)
    elif state == 'missing':
        live.unlink()
    elif state == 'unreadable':
        live.write_bytes(b'invalid sqlite')
    elif state == 'wrong-stamp':
        with closing(sqlite3.connect(live)) as db:
            db.execute("UPDATE alembic_version SET version_num='unsupported'")
            db.commit()
    backups.prune_sqlite_startup_backups(live)
    assert (point/'vibe.sqlite').exists() == (state != 'paired')
    assert live.exists() == (state != 'missing')
    assert opens == ([] if state == 'missing' else [live.resolve()])
    assert not (live.parent/'mobile').exists()


@pytest.mark.parametrize('selected', ['alias'], indirect=True)
@pytest.mark.parametrize('phase', ['paired', 'sealed'])
def test_selected_login_alias_is_verified(selected, phase):
    live, root, opens = selected
    assert live != live.resolve()
    _main(live, phase)
    point = _completed_sqlite_backup(root, 1)
    backups.prune_sqlite_startup_backups(live)
    assert opens == [live.resolve()] and point.exists() == (phase != 'paired')


@pytest.mark.parametrize('selected', ['alias'], indirect=True)
@pytest.mark.parametrize('redirect', ['state', 'vibe.sqlite'])
def test_login_alias_does_not_authorize_redirected_state_or_main(selected, redirect, tmp_path):
    live, root, opens = selected
    _main(live, 'paired')
    point = _completed_sqlite_backup(root, 1)
    source = live.parent if redirect == 'state' else live
    relocated = tmp_path/'elsewhere'
    source.rename(relocated)
    source.symlink_to(relocated, target_is_directory=(redirect == 'state'))
    assert backups._startup_sqlite_limit(live) == backups.SQLITE_BACKUP_RETENTION
    backups.prune_sqlite_startup_backups(live)
    assert not opens and (point/'vibe.sqlite').exists()


def test_retired_pair_restarts_through_common_pruner(selected, monkeypatch):
    live, root, opens = selected
    _main(live, 'paired')
    point = _completed_sqlite_backup(root, 1)
    protected = ['notes.txt', 'vibe.sqlite.replaced', 'vibe.sqlite.replaced-wal', 'vibe.sqlite.replaced.incoming']
    for name in protected:
        (point/name).write_bytes(b'keep')
    unlink = os.unlink
    def stop(name, *args, **kwargs):
        if os.path.basename(name) == 'vibe.sqlite':
            raise KeyboardInterrupt
        return unlink(name, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(os, 'unlink', stop)
        with pytest.raises(KeyboardInterrupt):
            backups.prune_sqlite_startup_backups(live)
    assert (point/'manifest.json.pruning').exists() and not (point/'manifest.json').exists()
    # A restored pre-cut main keeps a new candidate, but does not undo a
    # durable retirement. Reserved names do not prove who wrote the bytes.
    live.unlink()
    _main(live, None)
    new = _completed_sqlite_backup(root, 2)
    (point/'vibe.sqlite').write_bytes(b'replacement in reserved slot')
    assert backups.prune_sqlite_startup_backups(live) == 'ok'
    assert opens == [live.resolve()] * 2 and (new/'vibe.sqlite').exists()
    assert {p.name: p.read_bytes() for p in point.iterdir()} == dict.fromkeys(protected, b'keep')
