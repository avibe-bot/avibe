"""Relocation evidence comes from the service's own record, never a stored path's shape."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from config import home_record as record
from config.home_record import HomeMove, rebase_into_home, recorded_home_moves


FILE = Path('state/home-location.json')


@pytest.fixture
def note(monkeypatch):
    def start(home):
        home.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv('AVIBE_HOME', str(home))
        record.note_service_home()
    return start


def test_first_start_and_unchanged_home(note, tmp_path):
    home = tmp_path.resolve()
    note(home)
    file = home / FILE
    assert json.loads(file.read_bytes()) == {
        'version': 1, 'current': {'selected': str(home), 'physical': str(home)},
        'former': [], 'content_checked': False,
    }
    before = file.stat()
    note(home)
    after = file.stat()
    assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)
    assert recorded_home_moves() == ()


@pytest.mark.parametrize('copy', [True, False])
def test_rename_or_copy_and_segment_boundary(note, tmp_path, copy):
    a, b = (tmp_path.resolve() / n for n in ('home', 'new'))
    note(a)
    original = (a / FILE).read_bytes()
    if copy:
        shutil.copytree(a, b)
    else:
        a.rename(b)
    note(b)
    assert recorded_home_moves() == (HomeMove(str(a), str(b)),)
    assert rebase_into_home(str(a)) == b
    assert rebase_into_home(a / 'not/created') == b / 'not/created'
    assert not (b / 'not').exists()
    assert rebase_into_home(a.with_name('home-old') / 'x') is None
    assert rebase_into_home(b / 'x') is None
    if copy:
        assert (a / FILE).read_bytes() == original
        assert recorded_home_moves(a) == ()
    else:
        assert not a.exists()


def test_uncorrected_copy_never_maps_to_previous_home(note, tmp_path):
    a, b, c = (tmp_path.resolve() / n for n in 'abc')
    note(a)
    a.rename(b)
    note(b)
    shutil.copytree(b, c)
    assert recorded_home_moves(c) == ()
    assert rebase_into_home(a / 'file', c) is None
    assert rebase_into_home(a / 'file', b) == b / 'file'


def test_several_moves_and_return_to_a_former_root(note, tmp_path):
    a, b, c = (tmp_path.resolve() / n for n in 'abc')
    note(a)
    a.rename(b)
    note(b)
    b.rename(c)
    note(c)
    assert recorded_home_moves() == (HomeMove(str(a), str(c)), HomeMove(str(b), str(c)))
    assert [rebase_into_home(p / 'x') for p in (a, b)] == [c / 'x', c / 'x']
    c.rename(a)
    note(a)
    assert recorded_home_moves() == tuple(HomeMove(str(p), str(a)) for p in (a, b, c))
    assert rebase_into_home(a / 'x') is None
    assert rebase_into_home(c / 'x') == a / 'x'


def test_present_below_former_and_tail_is_lexical(note, tmp_path):
    a = tmp_path.resolve() / 'home'
    note(a)
    a.rename(tmp_path / 'staged')
    a.mkdir()
    b = a / 'new'
    (tmp_path / 'staged').rename(b)
    (a / 'link').symlink_to(tmp_path, target_is_directory=True)
    note(b)
    assert rebase_into_home(b / 'x') is None
    assert rebase_into_home(a / 'link/x') == b / 'link/x'


def test_alternate_spelling_and_then_move(note, tmp_path):
    a, b, old_link, new_link = (tmp_path.resolve() / n for n in ('a', 'b', 'old-link', 'new-link'))
    note(a)
    old_link.symlink_to(a, target_is_directory=True)
    note(old_link)
    assert recorded_home_moves() == ()  # same directory
    a.rename(b)
    new_link.symlink_to(b, target_is_directory=True)
    note(new_link)
    assert recorded_home_moves() == (HomeMove(str(old_link), str(new_link)), HomeMove(str(a), str(b)))
    assert rebase_into_home(a / 'x') == b / 'x'
    assert rebase_into_home(old_link / 'x') == new_link / 'x'
    assert rebase_into_home(new_link / 'x') is None
    assert rebase_into_home(b / 'x') is None


def test_dot_segments_in_selected_spelling_and_existing_record(note, tmp_path):
    base = tmp_path.resolve()
    physical, link = base / 'real', base / 'home'
    physical.mkdir()
    link.symlink_to(physical, target_is_directory=True)
    (base / 'x').mkdir()
    selection = base / 'x/../home'
    note(selection)
    file = physical / FILE
    doc = json.loads(file.read_bytes())
    assert doc['current'] == {'selected': str(link), 'physical': str(physical)}
    # A v1 writer could have saved the uncollapsed selection. Even if x
    # disappears, spelling it normally must not manufacture a move.
    doc['current']['selected'] = str(selection)
    file.write_text(json.dumps(doc))
    (base / 'x').rmdir()
    note(link)
    assert recorded_home_moves() == ()
    new = physical.rename(base / 'new')
    note(new)
    assert rebase_into_home(link / 'work') == new / 'work'
    assert rebase_into_home(selection / 'work') == new / 'work'


def test_rename_then_select_link_physical_pair_wins(note, tmp_path):
    a, b, link = (tmp_path.resolve() / n for n in ('a', 'b', 'link'))
    note(a)
    a.rename(b)
    link.symlink_to(b, target_is_directory=True)
    note(link)
    assert recorded_home_moves() == (HomeMove(str(a), str(link)), HomeMove(str(a), str(b)))
    assert rebase_into_home(a / 'media') == b / 'media'


def test_missing_malformed_unreadable_and_cli_never_writes(note, tmp_path, monkeypatch):
    a, b = (tmp_path.resolve() / n for n in 'ab')
    assert recorded_home_moves(a) == ()
    assert rebase_into_home(a / 'file', a) is None
    assert not a.exists()
    note(a)
    a.rename(b)
    original = (b / FILE).read_bytes()
    monkeypatch.setenv('AVIBE_HOME', str(b))
    subprocess.run([sys.executable, '-m', 'vibe', 'version'], check=True, capture_output=True, timeout=30)
    assert (b / FILE).read_bytes() == original
    assert recorded_home_moves() == ()
    note(b)
    assert recorded_home_moves() == (HomeMove(str(a), str(b)),)
    file = b / FILE
    with monkeypatch.context() as patch:
        def unreadable(_):
            raise PermissionError()
        patch.setattr(record, 'open_snapshot', unreadable)
        assert recorded_home_moves() == ()
        assert rebase_into_home(a / 'file') is None
    for broken in (b'{', b'[]', b'{"version":1}', b'{"version":true}'):
        file.write_bytes(broken)
        assert recorded_home_moves() == ()
        assert rebase_into_home(a / 'file') is None
        assert file.read_bytes() == broken


@pytest.mark.parametrize('failure', [None, 'read-only', 'replace', 'relocation', 'schema'])
def test_lock_holder_notes_before_controller_or_scheduling(note, tmp_path, monkeypatch, caplog, failure):
    import main
    from config import paths, atomic_io
    from core import controller, managed_skills, process_diagnostics
    from storage import home_relocation
    from vibe import device_cutover_handoff, runtime, system_secrets

    a, b = (tmp_path.resolve() / n for n in 'ab')
    note(a)
    a.rename(b)
    monkeypatch.setenv('AVIBE_HOME', str(b))
    paths.ensure_data_dirs()
    original = (b / FILE).read_bytes()
    events = []
    note_failed = failure in ('read-only', 'replace')
    expected = () if note_failed else (HomeMove(str(a), str(b)),)
    real_replace = atomic_io.replace_snapshot

    def replace(source, dest):
        if dest == b / FILE:
            assert runtime.current_process_owns_service_instance()
            events.append('replace')
            if failure == 'replace':
                raise PermissionError()
        real_replace(source, dest)

    def on_config():
        events.append('config')
        assert recorded_home_moves() == expected
        return SimpleNamespace(runtime=SimpleNamespace(default_cwd=str(b), log_level='INFO'))

    class Controller:
        def __init__(self, _config):
            events.append('controller')  # owns the Model Hub runtime
            assert recorded_home_moves() == expected

        def run(self):
            events.append('run')  # owns serving and scheduling

    monkeypatch.setattr(atomic_io, 'replace_snapshot', replace)
    monkeypatch.setattr(main, 'load_config', on_config)
    def prepare(_config):
        events.append('schema')
        if failure == 'schema':
            raise RuntimeError('schema failed')
        return SimpleNamespace(imported=False, db_path='', backup_path='')

    def relocate(_config):
        assert runtime.current_process_owns_service_instance()
        events.append('relocation')
        if failure == 'relocation':
            raise RuntimeError('relocation failed')

    monkeypatch.setattr(main, 'prepare_sqlite_state', prepare)
    monkeypatch.setattr(home_relocation, 'relocate_home_stores', relocate)
    monkeypatch.setattr(device_cutover_handoff, 'prepare_device_storage', lambda **_: SimpleNamespace(state='unavailable'))
    monkeypatch.setattr(managed_skills, 'prepare_builtin_skills', lambda: None)
    monkeypatch.setattr(controller, 'Controller', Controller)
    monkeypatch.setattr(system_secrets, 'controller_config', lambda cfg: cfg)
    monkeypatch.setattr(process_diagnostics, 'log_process_snapshot', lambda *_: None)
    monkeypatch.setattr(main.signal, 'signal', lambda *_: None)
    for name in ('raise_open_file_limit', 'observe_service_startup', 'setup_logging', 'shutdown_service_logging',
                 'start_macos_session_diagnostics', '_stop_owned_desktop_runtime_ui'):
        monkeypatch.setattr(main, name, lambda *_: None)
    state = b / 'state'
    if failure == 'read-only':
        state.chmod(0o500)
    try:
        if failure == 'read-only' and os.access(state, os.W_OK):
            pytest.skip('requires directory write permissions to be enforced')
        if failure == 'schema':
            with pytest.raises(SystemExit) as error:
                main.main()
            assert error.value.code == 1
            assert events == ['replace', 'config', 'schema']
            return
        main.main()
    finally:
        state.chmod(0o700)
    assert events == ([] if failure == 'read-only' else ['replace']) + ['config', 'schema', 'relocation', 'controller', 'run']
    warnings = [r for r in caplog.records if r.name == 'config.home_record']
    assert len(warnings) == int(note_failed)
    deferred = [r for r in caplog.records if r.levelname == 'WARNING' and 'Home store relocation deferred' in r.getMessage()]
    assert len(deferred) == int(failure == 'relocation')
    if note_failed:
        assert (b / FILE).read_bytes() == original
        assert not list(state.glob('.home-location.json.*'))
        monkeypatch.setattr(atomic_io, 'replace_snapshot', real_replace)
        note(b)
        assert recorded_home_moves() == (HomeMove(str(a), str(b)),)
