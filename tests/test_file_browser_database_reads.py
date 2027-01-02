"""User-selected browser reads must leave this instance's SQLite file descriptors alone."""
from contextlib import closing, suppress
import errno
from io import BytesIO
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from core import file_browser_service as fs


@pytest.fixture
def database(tmp_path, monkeypatch):
    home = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    (home / 'state').mkdir(parents=True)
    return home / 'state' / 'vibe.sqlite'


@pytest.mark.parametrize('mutate', [
    pytest.param(lambda p, src: fs.rename_path(str(p), 'renamed'), id='rename'),
    pytest.param(lambda p, src: fs.rename_path(str(src), p.name), id='rename-onto'),
    pytest.param(lambda p, src: fs.move_path(str(p), str(src), overwrite=True), id='move-from'),
    pytest.param(lambda p, src: fs.move_path(str(src), str(p), overwrite=True), id='move-onto'),
    pytest.param(lambda p, src: fs.delete_path(str(p)), id='delete'),
    pytest.param(lambda p, src: fs.write_file(str(p), 'changed'), id='save'),
    pytest.param(lambda p, src: fs.write_file(str(p), 'changed', create_only=True), id='create-over'),
    pytest.param(lambda p, src: fs.make_directory(str(p)), id='mkdir-over'),
    pytest.param(lambda p, src: fs.upload_file(str(p.parent), BytesIO(b'changed'), name=p.name, overwrite=True), id='upload'),
    pytest.param(lambda p, src: fs.copy_path(str(src), str(p), overwrite=True), id='copy-onto'),
])
def test_mutation_refuses_live_entry_without_changing_either_file(database, mutate):
    target = database.with_suffix('.sqlite-wal')
    target.write_bytes(b'original')
    source = database.parent / 'sibling'
    source.write_bytes(b'sibling')
    with pytest.raises(fs.FileBrowserError) as error:
        mutate(target, source)
    assert (error.value.status_code, error.value.code, str(error.value)) == (403, 'permission_denied', 'Permission denied')
    assert target.read_bytes() == b'original' and source.read_bytes() == b'sibling'


def test_mutation_aliases_and_independent_copies(database, tmp_path):
    database.write_bytes(b'original')
    sym, hard = tmp_path / 'symbolic', tmp_path / 'hard'
    sym.symlink_to(database)
    os.link(database, hard)
    aliases = [sym, hard, database.parent / '..' / database.parent.name / database.name]
    variant = database.with_name(database.name.swapcase())
    if variant.exists():
        aliases.append(variant)
    for alias in aliases:
        with pytest.raises(fs.FileBrowserError) as error:
            fs.delete_path(str(alias))
        assert error.value.code == 'permission_denied' and alias.samefile(database)
    assert database.read_bytes() == b'original'
    for independent in (database.parent / 'notes', tmp_path / database.name):
        independent.write_bytes(b'original')
        fs.write_file(str(independent), 'changed')
        assert independent.read_bytes() == b'changed'


def test_upload_rechecks_destination_after_streaming(database, tmp_path):
    database.write_bytes(b'original')
    dest = tmp_path / 'upload'

    class Stream(BytesIO):
        def read(self, n):
            if not dest.exists():
                os.link(database, dest)
            return super().read(n)

    with pytest.raises(fs.FileBrowserError) as error:
        fs.upload_file(str(tmp_path), Stream(b'changed'), name=dest.name, overwrite=True)
    assert error.value.code == 'permission_denied'
    assert dest.samefile(database) and database.read_bytes() == b'original'


def forbid_open(monkeypatch, protected):
    """Fail at the raw open, not at a later read/close or a binary content check."""
    import builtins
    import io

    def checked(opener):
        def check(path, *args, **kwargs):
            if not isinstance(path, int):
                try:
                    info = os.stat(path, dir_fd=kwargs.get('dir_fd'))
                except FileNotFoundError:
                    pass
                else:
                    assert (info.st_dev, info.st_ino) not in protected, 'raw open of protected identity'
            return opener(path, *args, **kwargs)
        return check

    for module in (os, builtins, io):
        monkeypatch.setattr(module, 'open', checked(module.open))


@pytest.mark.parametrize('name', ['vibe.sqlite', 'archive.sqlite'])
def test_browser_never_opens_live_family_or_aliases(database, tmp_path, monkeypatch, name):
    database = database.with_name(name)
    ordinary = database.parent / 'notes'
    ordinary.write_bytes(b'needle')
    copy = tmp_path / database.name  # Independent copy, even with the same name and bytes.
    copy.write_bytes(b'needle')
    protected, spellings = set(), []
    for suffix in ('', '-journal', '-wal', '-shm'):
        path = database.with_name(database.name + suffix)
        path.write_bytes(b'needle')  # Refusal must not rely on SQLite-looking bytes.
        hard, sym = tmp_path / ('hard' + suffix), tmp_path / ('sym' + suffix)
        os.link(path, hard)
        sym.symlink_to(path)
        st = path.stat()
        protected.add((st.st_dev, st.st_ino))
        spellings.extend((path, hard, sym))
    forbid_open(monkeypatch, protected)
    for path in spellings:
        for read in (fs.metadata, fs.file_content):
            with pytest.raises(fs.FileBrowserError) as error:
                read(str(path))
            assert (error.value.status_code, error.value.code) == (403, 'permission_denied')
    for path in (ordinary, copy):
        assert fs.metadata(str(path))['text']
        assert fs.file_content(str(path)).data == b'needle'
    assert {row['path'] for row in fs.search(str(tmp_path), 'needle')['results']} == {str(ordinary), str(copy)}


def test_content_checks_final_resolved_file_before_open(database, tmp_path, monkeypatch):
    database.write_bytes(b'fixture')  # No SQLite connection, and the sentinel never opens this inode.
    alias = tmp_path / 'ordinary-name'
    os.link(database, alias)
    st = database.stat()
    forbid_open(monkeypatch, {(st.st_dev, st.st_ino)})
    for target in (database, alias):
        raw = str(target.parent / 'absent' / '..' / target.name)
        for download in (False, True):
            with pytest.raises(fs.FileBrowserError) as error:
                fs.file_content(raw, download=download, range_header='bytes=0-1')
            assert error.value.code == 'permission_denied'


def test_nondirectory_is_positive_absence_not_uncertain_identity(database, tmp_path):
    from core.agent_core.tools.paths import open_regular

    untraversable = database.parent / 'mobile'
    untraversable.touch()
    ordinary = tmp_path / 'notes'
    ordinary.write_bytes(b'hello')
    with os.fdopen(open_regular(str(ordinary)), 'rb') as handle:
        assert handle.read() == b'hello'
    # Restore the normal private-root layout for the separate browser contract;
    # the browser's pre-existing mobile boundary fails closed on a malformed root.
    untraversable.unlink()
    link = tmp_path / 'link'
    link.symlink_to(ordinary / 'missing')
    assert fs.metadata(str(link))['kind'] == 'symlink'


def test_absent_side_names_follow_the_directory_case_rules(database):
    database.touch()
    # Observe case lookup on this test-owned volume independently of the guard.
    alternate = database.with_name(database.name.upper())
    insensitive = alternate.exists()
    for suffix in ('-wal', '-shm', '-journal'):
        variant = database.with_name((database.name + suffix).upper())
        with pytest.raises(fs.FileBrowserError) as error:
            fs.file_content(str(variant))
        assert error.value.code == ('permission_denied' if insensitive else 'not_found')
        if insensitive:
            with pytest.raises(fs.FileBrowserError) as error:
                fs.write_file(str(variant), 'changed', create_only=True)
            assert error.value.code == 'permission_denied' and not variant.exists()
        else:
            variant.write_bytes(b'distinct')
            assert fs.file_content(str(variant)).data == b'distinct'


def test_case_only_db_spellings_keep_both_side_file_families(database, tmp_path, monkeypatch):
    from pathlib import PureWindowsPath

    from core import live_database_files as guard

    # WindowsPath equality folds case even when NTFS uses case-sensitive lookup.
    # Give both Windows spellings distinct real side files on any test volume.
    class WindowsName(PureWindowsPath):
        def resolve(self):
            return self.with_name('VIBE.SQLITE')

    configured = WindowsName('C:/instance/state/vibe.sqlite')
    resolved = configured.resolve()
    assert configured == resolved and str(configured) != str(resolved)
    monkeypatch.setattr(guard.paths, 'get_sqlite_state_path', lambda: configured)
    stat_file = guard._stat
    physical = {}
    for family, base in enumerate((configured, resolved)):
        for suffix in ('-wal', '-shm', '-journal'):
            side = tmp_path / f'family{family}{suffix}'
            side.touch()
            physical[str(base) + suffix] = side

    def lookup(path, dir_fd=None):
        if isinstance(path, WindowsName):
            side = physical.get(str(path))
            return side.stat() if side is not None else None
        return stat_file(path, dir_fd)

    monkeypatch.setattr(guard, '_stat', lookup)
    for side in physical.values():
        with pytest.raises(guard.LiveDatabaseRead):
            guard.require_non_database_file(side)
    independent = tmp_path / 'VIBE.SQLITE-wal'
    independent.write_bytes(b'ordinary')
    assert fs.file_content(str(independent)).data == b'ordinary'


def test_reserved_absent_side_files_beside_db_link_and_its_target(database, tmp_path):
    real = tmp_path / 'actual'
    real.touch()
    database.symlink_to(real)
    for name in (database, real):
        side = name.with_name(name.name + '-wal')
        for read in (fs.metadata, fs.file_content):
            with pytest.raises(fs.FileBrowserError) as error:
                read(str(side))
            assert error.value.code == 'permission_denied'


@pytest.mark.parametrize('failure', [errno.EIO, errno.EACCES])
def test_cannot_establish_database_identity_is_not_absence(database, tmp_path, monkeypatch, failure):
    from core.live_database_files import require_non_database_file

    ordinary = tmp_path / 'notes'
    ordinary.touch()
    require_non_database_file(ordinary)  # An absent instance database is normal.
    original = os.stat

    def failed(path, *args, **kwargs):
        if path == database:
            raise OSError(failure, 'unavailable')
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, 'stat', failed)
    with pytest.raises(PermissionError) as denied:
        require_non_database_file(ordinary)
    assert denied.value.errno == errno.EACCES


def test_copy_move_and_undo_readers_do_not_open_live_alias(database, tmp_path, monkeypatch):
    database.write_text('replacement')
    root = tmp_path / 'source'
    root.mkdir()
    selected = root / 'note'
    selected.write_text('original')
    undo = fs.replace(str(root), 'original', 'replacement')['undo_token']
    selected.unlink()
    os.link(database, selected)
    st = database.stat()
    forbid_open(monkeypatch, {(st.st_dev, st.st_ino)})
    dest = tmp_path / 'dest'
    for source in (selected, root):
        with pytest.raises(fs.FileBrowserError) as error:
            fs.copy_path(str(source), str(dest))
        assert error.value.code == 'permission_denied'
        assert not dest.exists()
    if os.name == 'posix':
        def cross_device(*_args):
            raise OSError(errno.EXDEV, 'cross-device link')
        monkeypatch.setattr(fs, '_os_rename_noreplace', cross_device)
        with pytest.raises(fs.FileBrowserError) as error:
            fs.move_path(str(selected), str(dest))
        assert error.value.code == 'permission_denied'
        assert selected.exists() and not dest.exists()
    assert fs.replace(str(root), 'replacement', 'different')['files_changed'] == 0
    assert fs.undo_replace(undo)['skipped'] == [{'path': str(selected), 'reason': 'unreadable'}]


@pytest.mark.skipif(os.name != 'posix', reason='process-owned POSIX record locks')
@pytest.mark.parametrize('held', ['reader', 'writer'])
def test_browser_preserves_transaction_locks(database, held):
    # A separate PID probes the disposable file with an advisory lock spanning the
    # file. No competing SQLite transactions, data reads or writes. A shared probe
    # specifically observes a writer lock, not merely its shared reader lock.
    probe = '''
import errno, fcntl, sys
with open(sys.argv[1], 'r+b') as file:
    try:
        mode = fcntl.LOCK_EX if sys.argv[2] == 'reader' else fcntl.LOCK_SH
        fcntl.lockf(file, mode | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno not in {errno.EAGAIN, errno.EACCES}:
            raise
        print('excluded')
    else:
        print('free')
'''
    def observe():
        return subprocess.run([sys.executable, '-I', '-c', probe, str(database), held],
                              capture_output=True, text=True, timeout=10, check=True).stdout.strip()

    with closing(sqlite3.connect(database)) as conn:
        conn.execute('PRAGMA journal_mode=DELETE')
        conn.execute('CREATE TABLE example (value)')
        conn.execute('BEGIN' if held == 'reader' else 'BEGIN IMMEDIATE')
        conn.execute('SELECT * FROM example').fetchall()
        assert observe() == 'excluded'
        for read in (fs.metadata, fs.file_content, lambda _: fs.search(str(database.parent.parent), 'needle')):
            with suppress(fs.FileBrowserError):
                read(str(database))
            assert observe() == 'excluded'
        conn.rollback()
        assert observe() == 'free'
