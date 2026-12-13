"""First consumers of a renamed or copied home, including launches after a missed sweep."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from config.home_record import note_service_home, rebase_into_home
from core import managed_runtime, show_runtime
from core.cloudflared_runtime import CloudflaredRuntimeManager
from core.direct_transport_runtime import DirectTransportRuntimeManager
from core.git_runtime import GitRuntimeManager
from core.ripgrep_runtime import RipgrepRuntimeManager
from core.show_git import PRE_TURN
from core.tmux_runtime import TmuxRuntimeManager
from core.voice_codec_runtime import VoiceCodecRuntimeManager
from storage import home_relocation as relocation
from tests.test_cloudflared_runtime import _pin_test_cloudflared
from tests.test_direct_transport_runtime import published  # noqa: F401
from tests.test_home_relocation import move, record, stopped  # noqa: F401
from tests.test_managed_runtime import _write_subclass_runtime_fixture
from tests.test_ripgrep_runtime import pin_test_ripgrep
from tests.test_show_git import _native_git, _repo, _workspace, resolved_git  # noqa: F401
from tests.test_tmux_runtime import _write_manifest, _write_tmux_archive
from tests.fixtures.voice_codec import write_test_manifest
from tests.show_runtime_npm_helpers import write_npm_runtime_project
from tests.test_show_runtime_npm import _install_fake_binary
from vibe import remote_access


def forbidden(*args, **kwargs):
    pytest.fail('unexpected launch, download or store access')


def sweep(config, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, 'Popen', forbidden)
        patch.setattr(managed_runtime, 'fetch_to_path', forbidden)
        patch.setattr(managed_runtime, 'fetch_bytes', forbidden)
        patch.setattr(show_runtime, '_resolve_node_command', forbidden)
        patch.setattr('core.voice_codec_runtime._probe_version', forbidden)
        relocation.relocate_home_stores(config)


@pytest.mark.parametrize('manager_type', [GitRuntimeManager, RipgrepRuntimeManager, TmuxRuntimeManager,
                                         CloudflaredRuntimeManager, VoiceCodecRuntimeManager, DirectTransportRuntimeManager])
@pytest.mark.parametrize('damage', [False, True])
def test_moved_tool_offline_or_pinned_repair(stopped, monkeypatch, tmp_path, request, manager_type, damage):
    old, config = stopped
    codec_manifest = None
    if manager_type is GitRuntimeManager:
        _, manifest = _write_subclass_runtime_fixture(tmp_path, 'git')
        monkeypatch.setenv('VIBE_GIT_MANIFEST_PATH', str(manifest))
    elif manager_type is RipgrepRuntimeManager:
        pin_test_ripgrep(tmp_path, monkeypatch)
    elif manager_type is TmuxRuntimeManager:
        manifest = _write_manifest(tmp_path, _write_tmux_archive(tmp_path))
        monkeypatch.setenv('VIBE_TMUX_MANIFEST_PATH', str(manifest))
    elif manager_type is CloudflaredRuntimeManager:
        _pin_test_cloudflared(tmp_path, monkeypatch)
    elif manager_type is VoiceCodecRuntimeManager:
        # A stand-in for the native library/load probe: still use the real
        # installer, checksum and selection even on hosts without libopus.
        # Like a shipped pin, the manifest sits outside the home that moves.
        pin = tmp_path / 'pin'
        pin.mkdir()
        lib = pin / 'codec'
        lib.write_bytes(b'pinned fixture')
        codec_manifest = write_test_manifest(pin, lib, version='1.5.2', team_id='68B2SQ6YK3')
        monkeypatch.setattr('core.voice_codec_runtime.satisfies_team', lambda binary, team: True)
        def load(path):
            assert path.read_bytes() == b'pinned fixture'
            return '1.5.2'
        monkeypatch.setattr('core.voice_codec_runtime._probe_version', load)
        # A shipped build takes its manifest from the package; the relocation sweep builds its own
        # managers with no argument. Hand it this test's manifest the way the package would.
        real = VoiceCodecRuntimeManager.__init__
        def with_manifest(self, *args, **kwargs):
            kwargs.setdefault('manifest_path', codec_manifest)
            real(self, *args, **kwargs)
        monkeypatch.setattr('core.voice_codec_runtime.VoiceCodecRuntimeManager.__init__', with_manifest)
    else:
        request.getfixturevalue('published')
    original = manager_type(manifest_path=codec_manifest) if manager_type is VoiceCodecRuntimeManager else manager_type()
    result = original.ensure()
    assert result['ok'], result
    binary = original.resolve_binary()
    assert binary and binary.is_relative_to(old)
    before = binary.read_bytes()
    note_service_home()
    new = move(old, monkeypatch)
    dest = new / binary.relative_to(old)
    marker = tmp_path / 'ran'
    if damage:
        dest.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 1\n')
    sweep(config, monkeypatch)
    manager = manager_type(manifest_path=codec_manifest) if manager_type is VoiceCodecRuntimeManager else manager_type(offline=True)
    pointer = json.loads((manager.runtime_dir / 'current.json').read_bytes())
    assert record(new)['former'][0]['files_done'] is True
    monkeypatch.setattr(managed_runtime, 'fetch_to_path', forbidden)
    if damage:
        assert Path(pointer['install_dir']).is_relative_to(old)
        assert manager.resolve_binary() is None
        assert manager.ensure()['ok']  # Reinstall from the producer's verified archive cache.
        assert manager.resolve_binary().read_bytes() == before
        assert not marker.exists()
    else:
        assert Path(pointer['install_dir']).is_relative_to(new)
        assert manager.resolve_binary() == dest
    assert not old.exists()


def test_direct_transport_still_requires_current_pin(stopped, monkeypatch, published):
    old, config = stopped
    manager = DirectTransportRuntimeManager()
    assert manager.ensure()['ok']
    payload, path, _, _ = published
    payload['provenance'] = {'source_sha': 'a' * 40}
    path.write_text(json.dumps(payload))
    assert manager.resolve_binary() is None
    note_service_home()
    new = move(old, monkeypatch)
    sweep(config, monkeypatch)
    assert record(new)['former'][0]['files_done']
    current = new / 'runtime/direct-transport/current.json'
    assert Path(json.loads(current.read_bytes())['install_dir']).is_relative_to(old)


def test_digestless_legacy_tmux_cannot_be_admitted_without_a_probe(stopped, tmp_path, monkeypatch):
    old, config = stopped
    manifest = _write_manifest(tmp_path, _write_tmux_archive(tmp_path), include_binary_sha256=False)
    monkeypatch.setenv('VIBE_TMUX_MANIFEST_PATH', str(manifest))
    manager = TmuxRuntimeManager()
    assert manager.ensure()['ok']
    pointer = manager.runtime_dir / 'current.json'
    meta = Path(json.loads(pointer.read_bytes())['install_dir']) / manager.spec.metadata_filename
    fields = json.loads(meta.read_bytes())
    del fields['binary_sha256'], fields['runtime_id']
    meta.write_text(json.dumps(fields))
    note_service_home()
    new = move(old, monkeypatch)
    sweep(config, monkeypatch)
    assert record(new)['former'][0]['files_done']
    assert Path(json.loads((new / pointer.relative_to(old)).read_bytes())['install_dir']).is_relative_to(old)


def test_previous_offline_pin_and_recorded_connector_cannot_bypass_verification(stopped, tmp_path, monkeypatch):
    old, config = stopped
    _pin_test_cloudflared(tmp_path, monkeypatch)
    manager = CloudflaredRuntimeManager()
    assert manager.ensure()['ok']
    binary = manager.resolve_binary()
    with remote_access._connector_lifecycle():
        remote_access._write_state(123, config, str(binary), 'http://127.0.0.1')
    _pin_test_cloudflared(tmp_path, monkeypatch, version='2026.10.1')
    assert manager.resolve_binary() == binary
    config.remote_access.vibe_cloud.cloudflared_path = str(binary)
    note_service_home()
    before = tree(old / 'runtime')
    new = move(old, monkeypatch, copy=True)
    for name in ('cloudflared/current.json', 'remote-access-cloudflared.json'):
        copied = new / 'runtime' / name
        copied.unlink()
        copied.hardlink_to(old / 'runtime' / name)
    assert remote_access._resolve_binary(config) is None  # Even if startup never reached files.
    monkeypatch.setattr(remote_access, '_read_text_tail', forbidden)
    assert remote_access._observed_cloudflared_origin_service() is None
    sweep(config, monkeypatch)
    current = new / binary.relative_to(old)
    assert remote_access._resolve_binary(config) == str(current)
    assert remote_access._read_state()['binary_path'] == str(current)
    assert config.remote_access.vibe_cloud.cloudflared_path == str(binary)
    assert tree(old / 'runtime') == before
    current.write_text('#!/bin/sh\nexit 0\n')
    monkeypatch.setattr(subprocess, 'Popen', forbidden)
    assert remote_access._resolve_binary(config) is None
    # This also closes the bypass when there has never been a relocation.
    (new / 'state/home-location.json').unlink()
    config.remote_access.vibe_cloud.cloudflared_path = ''
    assert remote_access._resolve_binary(config) is None


def tree(directory):
    return {p.relative_to(directory): p.read_bytes() for p in directory.rglob('*') if p.is_file()}


def test_git_copy_commit_is_local_even_for_hardlinked_gitfile(stopped, monkeypatch, resolved_git):
    old, config = stopped
    workspace = _workspace()
    (workspace / 'page').write_text('original')
    assert _repo(workspace.name, resolved_git).checkpoint(PRE_TURN)
    previous = _native_git(workspace, 'rev-parse', 'HEAD').stdout
    before = tree(old / 'show-git'), tree(old / 'show')
    note_service_home()
    new = move(old, monkeypatch, copy=True)
    copied = new / workspace.relative_to(old)
    pointer = copied / '.git'
    pointer.unlink()
    pointer.hardlink_to(workspace / '.git')
    sweep(config, monkeypatch)
    assert pointer.read_text() == f'gitdir: {new}/show-git/{workspace.name}.git\n'
    (copied / 'page').write_text('copy')
    _native_git(copied, '-c', 'user.name=Test', '-c', 'user.email=test@example.org', 'commit', '-am', 'local')
    assert _native_git(copied, 'rev-parse', 'HEAD').stdout != previous
    assert (new / 'show-git' / f'{workspace.name}.git' / 'refs/heads/main').read_text() == _native_git(copied, 'rev-parse', 'HEAD').stdout
    assert (tree(old / 'show-git'), tree(old / 'show')) == before


@pytest.mark.parametrize('noted', [False, True])
def test_no_recorded_move_leaves_generated_files_alone(stopped, tmp_path, monkeypatch, resolved_git, noted):
    old, config = stopped
    pin_test_ripgrep(tmp_path, monkeypatch)
    assert RipgrepRuntimeManager().ensure()['ok']
    page = _workspace()
    (page / 'page').write_text('original')
    assert _repo(page.name, resolved_git).checkpoint(PRE_TURN)
    new = old.rename(old.with_name('new'))
    monkeypatch.setenv('AVIBE_HOME', str(new))
    if noted:
        note_service_home()
    files = [new / 'runtime/ripgrep/current.json', new / page.relative_to(old) / '.git']
    before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in files]
    sweep(config, monkeypatch)
    assert [(p.read_bytes(), p.stat().st_mtime_ns) for p in files] == before
    assert not record(new)['former'] if noted else not (new / 'state/home-location.json').exists()


def test_sweep_does_not_create_directories_or_missing_guards(stopped, tmp_path, monkeypatch):
    old, config = stopped
    _pin_test_cloudflared(tmp_path, monkeypatch)
    manager = CloudflaredRuntimeManager()
    assert manager.ensure()['ok']
    with remote_access._connector_lifecycle():
        remote_access._write_state(123, config, str(manager.resolve_binary()), 'http://127.0.0.1')
    note_service_home()
    new = move(old, monkeypatch)
    runtime = new / 'runtime'
    guards = [runtime / 'cloudflared/.install.lock', runtime / 'remote-access-connector.lock']
    for guard in guards:
        guard.unlink()
    before = tree(runtime)
    sweep(config, monkeypatch)
    assert not (runtime / 'ripgrep').exists() and all(not g.exists() for g in guards)
    assert tree(runtime) == before
    assert record(new)['former'][0]['stores_done'] and not record(new)['former'][0].get('files_done')


@pytest.mark.parametrize('other', ['bin/cloudflared', 'runtime/cloudflared/other'])
def test_connector_must_match_the_admitted_binary(stopped, tmp_path, monkeypatch, other):
    old, config = stopped
    _pin_test_cloudflared(tmp_path, monkeypatch)
    manager = CloudflaredRuntimeManager()
    assert manager.ensure()['ok']
    binary = manager.resolve_binary()
    (old / other).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(binary, old / other)
    with remote_access._connector_lifecycle():
        remote_access._write_state(123, config, str(old / other), 'http://127.0.0.1')
    note_service_home()
    new = move(old, monkeypatch)
    state = new / 'runtime/remote-access-cloudflared.json'
    before = state.read_bytes()
    sweep(config, monkeypatch)
    assert CloudflaredRuntimeManager().resolve_binary() == new / binary.relative_to(old)
    assert state.read_bytes() == before and record(new)['former'][0]['files_done']


def test_files_only_retry_and_exact_git_targets(stopped, monkeypatch):
    old, config = stopped
    for sid in ('ses1', 'ses2', 'ses3', 'ses4', 'ses5', 'ses6', 'ses7', 'ses8', 'ses9', 'ses10'):
        page = _workspace(sid)
        repo = old / 'show-git' / f'{sid}.git'
        (repo / 'objects').mkdir(parents=True)
        (repo / 'HEAD').write_text('ref: refs/heads/main\n')
        line = f'gitdir: {repo}\n'
        (page / '.git').write_text({'ses3': line + '\n', 'ses4': line.replace('ses4', 'ses1'),
                                    'ses5': line.replace('show-git', 'x/../show-git')}.get(sid, line))
    note_service_home()
    new = move(old, monkeypatch, copy=True)
    shutil.rmtree(new / 'show-git/ses6.git')
    shutil.rmtree(new / 'show/ses7')
    (new / 'show/ses7').symlink_to(old / 'show/ses7', target_is_directory=True)
    shutil.rmtree(new / 'show-git/ses8.git')
    (new / 'show-git/ses8.git').symlink_to(old / 'show-git/ses8.git', target_is_directory=True)
    (new / 'show-git/ses9.git/HEAD').unlink()
    (new / 'show-git/ses10.git/objects').rmdir()
    from config import atomic_io
    replace = atomic_io.replace_snapshot
    writes = []
    def interrupt(source, path):
        if path.name == '.git':
            if writes:
                raise TimeoutError
            writes.append(path)
        return replace(source, path)
    with monkeypatch.context() as patch:
        patch.setattr(atomic_io, 'replace_snapshot', interrupt)
        sweep(config, patch)
    assert len(writes) == 1
    item = record(new)['former'][0]
    assert item['stores_done'] and not item.get('files_done')
    monkeypatch.setattr(relocation, 'prepared_home_writer', forbidden)
    sweep(config, monkeypatch)
    for page in (new / 'show').iterdir():
        expected = new if page.name in ('ses1', 'ses2') else old
        assert (page / '.git').read_text() == (old / 'show' / page.name / '.git').read_text().replace(str(old), str(expected))
    assert record(new)['former'][0]['files_done']
    # The v1 reader and service note preserve extension fields on a subsequent move.
    again = new.rename(new.with_name('again'))
    monkeypatch.setenv('AVIBE_HOME', str(again))
    note_service_home()
    assert record(again)['former'][0]['files_done']
    assert rebase_into_home(old / 'file') == again / 'file'


@pytest.mark.parametrize('damage', ['manifest_source', 'archive_sha256', 'rejected_link_loop'])
def test_rejected_show_install_finishes_without_rewriting(stopped, tmp_path, monkeypatch, damage):
    from tests.test_ui_show_pages import _write_runtime_archive, _write_runtime_manifest
    old, config = stopped
    manifest = _write_runtime_manifest(tmp_path, _write_runtime_archive(tmp_path))
    monkeypatch.setenv('VIBE_SHOW_RUNTIME_MANIFEST_PATH', str(manifest))
    monkeypatch.setattr(show_runtime, '_resolve_node_command', lambda: ['node'])
    monkeypatch.setattr(show_runtime, '_node_version', lambda node: (22, 14, 0))
    manager = show_runtime.ShowRuntimeManager(runtime_source='manifest-cache', auto_install=True)
    assert manager.prepare()['ok']
    manager.stop()
    note_service_home()
    new = move(old, monkeypatch)
    pointer = new / 'runtime/show-runtime/current.json'
    selection = json.loads(pointer.read_bytes())
    install = new / Path(selection['install_dir']).relative_to(old)
    if damage == 'rejected_link_loop':
        # Reject at provider admission, before the entrypoint is needed.
        selection['provider'] = 'npm'
        pointer.write_text(json.dumps(selection))
        entry = install / 'node_modules/@avibe/show-runtime/dist/cli.js'
        entry.unlink()
        entry.symlink_to(entry.name)
    else:
        metadata = install / '.vibe-show-runtime.json'
        fields = json.loads(metadata.read_bytes())
        fields[damage] = 'other-source' if damage == 'manifest_source' else '0' * 64
        metadata.write_text(json.dumps(fields))
    before = pointer.read_bytes()
    sweep(config, monkeypatch)
    assert pointer.read_bytes() == before
    assert record(new)['former'][0]['files_done'] is True


@pytest.mark.parametrize('source', ['manifest-cache', 'archive', 'npm'])
@pytest.mark.parametrize('escape', [False, True])
def test_show_offline_prewarm_or_repair(stopped, tmp_path, monkeypatch, source, escape):
    from tests.test_ui_show_pages import _write_runtime_archive, _write_runtime_manifest
    old, config = stopped
    monkeypatch.setenv('VIBE_SHOW_RUNTIME_SOURCE', source)
    monkeypatch.setattr(show_runtime, '_resolve_node_command', lambda: ['node'])
    monkeypatch.setattr(show_runtime, '_node_version', lambda node: (22, 14, 0))
    if source == 'npm':
        project = write_npm_runtime_project(tmp_path / 'project')
        monkeypatch.setenv('VIBE_SHOW_RUNTIME_NPM_PROJECT', str(project))
        monkeypatch.setattr(show_runtime, '_resolve_command', lambda cmd: [cmd])
        def install(args, **kwargs):
            assert args[:2] == ['npm', 'ci']
            cli = _install_fake_binary(Path(args[args.index('--prefix') + 1]))
            target = cli.rename(cli.parent.parent / 'launcher')
            cli.symlink_to(os.path.relpath(target, cli.parent))
            return SimpleNamespace(returncode=0)
        monkeypatch.setattr(subprocess, 'run', install)
    else:
        archive = _write_runtime_archive(tmp_path)
        if source == 'archive':
            monkeypatch.setenv('VIBE_SHOW_RUNTIME_ARCHIVE_PATH', str(archive))
        else:
            monkeypatch.setenv('VIBE_SHOW_RUNTIME_MANIFEST_PATH', str(_write_runtime_manifest(tmp_path, archive)))
    first = show_runtime.ShowRuntimeManager(auto_install=True)
    prepared = first.prepare()
    assert prepared['ok'], prepared
    entry = Path(first._installed_managed_runtime_command(offline=True)[-1])
    first.stop()
    relative = {'manifest-cache': '', 'archive': 'prebuilt', 'npm': 'package'}[source]
    pointer = Path('runtime/show-runtime') / relative / 'current.json'
    previous = (old / pointer).read_bytes()
    note_service_home()
    new = move(old, monkeypatch, copy=escape)
    current = new / entry.relative_to(old)
    if escape:
        current.unlink()
        current.symlink_to(entry)
    sweep(config, monkeypatch)
    assert record(new)['former'][0]['files_done']
    manager = show_runtime.ShowRuntimeManager(offline=True, auto_install=True)
    monkeypatch.setattr(managed_runtime, 'fetch_to_path', forbidden)
    monkeypatch.setattr(managed_runtime, 'fetch_bytes', forbidden)
    if escape:
        assert (new / pointer).read_bytes() == previous
        if source != 'manifest-cache':
            result = manager.prepare()
            assert result['ok'], result
            assert Path(manager._installed_managed_runtime_command(offline=True)[-1]).resolve().is_relative_to(new)
        assert (old / pointer).read_bytes() == previous
        manager.stop()
        return
    assert Path(json.loads((new / pointer).read_bytes())['install_dir']).is_relative_to(new)
    # Exercise the UI's actual startup entry point, isolating the process and health check.
    calls = []
    monkeypatch.setattr(show_runtime, 'get_show_runtime_manager', lambda: manager)
    monkeypatch.setattr(manager, '_sweep_orphan_runtime_servers', lambda: None)
    monkeypatch.setattr(manager, '_read_startup_url', lambda **kw: asyncio.sleep(0, result='http://127.0.0.1:12345'))
    monkeypatch.setattr(manager, '_healthy', lambda url: asyncio.sleep(0, result=True))
    monkeypatch.setattr('core.show_vault.ShowVaultSnapshot', lambda _: SimpleNamespace(environment=dict, close=lambda: None))
    monkeypatch.setattr(subprocess, 'Popen', lambda args, **kw: calls.append(args) or SimpleNamespace(poll=lambda: None))
    monkeypatch.setattr(subprocess, 'run', forbidden)
    try:
        assert asyncio.run(show_runtime.prewarm_show_runtime()).available
        assert len(calls) == 1 and str(current) in calls[0]
    finally:
        manager._process = None
        manager.stop()


def test_busy_install_or_expired_hash_retries_without_opening_sql(stopped, tmp_path, monkeypatch):
    old, config = stopped
    pin_test_ripgrep(tmp_path, monkeypatch)
    assert RipgrepRuntimeManager().ensure()['ok']
    note_service_home()
    new = move(old, monkeypatch)
    manager = RipgrepRuntimeManager(offline=True)
    pointer = manager.runtime_dir / 'current.json'
    before = pointer.read_bytes()
    lock = manager._acquire_mutation_lock()
    assert lock
    try:
        sweep(config, monkeypatch)
    finally:
        manager._release_mutation_lock(lock)
    assert record(new)['former'][0]['stores_done'] and not record(new)['former'][0].get('files_done')
    monkeypatch.setattr(relocation, 'prepared_home_writer', forbidden)
    digest = managed_runtime.file_sha256
    with monkeypatch.context() as patch:
        def expire(path, **kwargs):
            patch.setattr(relocation, 'monotonic', lambda: float('inf'))
            return digest(path, **kwargs)
        patch.setattr(managed_runtime, 'file_sha256', expire)
        sweep(config, patch)
    assert pointer.read_bytes() == before and not record(new)['former'][0].get('files_done')
    sweep(config, monkeypatch)
    assert record(new)['former'][0]['files_done'] and manager.resolve_binary().is_relative_to(new)
