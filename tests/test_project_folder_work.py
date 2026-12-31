"""A Project drive cannot occupy the HTTP loop, a shared worker or the SQLite writer."""
import asyncio
import errno
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from core import command_runner, file_browser_work, folder_health, watch_worker
from core.services import skills
from storage import projects_service
from storage.importer import ensure_sqlite_state
from tests.ui_server_test_helpers import csrf_headers
from vibe import api, ui_server
from vibe.i18n import t


def _error(response, code):
    assert response.status_code == 423, response.status_code
    expected = {'code': code, 'message': t('error.' + code, 'en')}
    if sys.platform == 'darwin':
        expected['on_macos'] = True
    assert response.get_json() == {'ok': False, 'error': expected}


def _client():
    ensure_sqlite_state()
    client = ui_server.app.test_client()
    return client, csrf_headers(client)


def _create(client, directory, headers):
    return client.post('/api/projects', json={'folder_path': str(directory)}, headers=headers)


def test_silent_project_never_admits_a_mutation_or_loses_a_neighbour(tmp_path, monkeypatch, guard_loop_folders):
    client, headers = _client()
    project, other = tmp_path / 'project', tmp_path / 'other'
    guard_loop_folders(project, other)
    for directory in (project, other):
        directory.mkdir()
    first, second = (_create(client, d, headers).get_json()['id'] for d in (project, other))
    target = project / 'AGENTS.md'
    target.write_text('old')
    monkeypatch.setattr(api, 'resolve_cli_path', lambda name: sys.executable)
    release = threading.Event()
    try:
        with pytest.raises(folder_health.FolderTimeout):
            folder_health.read_folder_sync(project, lambda: release.wait(15), timeout=.2)
        route = f'/api/projects/{first}/agents-md'
        assert client.get(f'/api/projects/{second}/agents-md').status_code == 200
        _error(client.get(route), 'folder_silent')
        _error(client.put(route, json={'content': 'new'}, headers=headers), 'folder_silent_unchanged')
        _error(_create(client, project, headers), 'folder_silent_unchanged')
        change = {'folder_path': str(project), 'display_name': 'must not land'}
        _error(client.patch(f'/api/projects/{second}', json=change, headers=headers), 'folder_silent_unchanged')
        assert client.get(f'/api/projects/{second}').get_json()['display_name'] == 'other'
        query = f'?scope=project&project_id={first}'
        for suffix in ('', '/check'):
            _error(client.get('/api/skills' + suffix + query), 'folder_silent')
        body = {'scope': 'project', 'project_id': first, 'source': 'demo', 'name': 'demo'}
        for suffix in ('', '/update'):
            _error(client.post('/api/skills' + suffix, json=body, headers=headers), 'folder_silent_unchanged')
        _error(client.delete('/api/skills/demo' + query, headers=headers), 'folder_silent_unchanged')
    finally:
        release.set()
    assert target.read_text() == 'old'
    _wait_for_release(project)


def test_another_write_stuck_in_the_folder_does_not_cast_doubt_on_a_project(tmp_path):
    client, headers = _client()
    other, target = tmp_path / 'other', tmp_path / 'target'
    for directory in (other, target):
        directory.mkdir()
    project = _create(client, other, headers).get_json()['id']
    release = threading.Event()

    def write():
        folder_health.folder_step(publish=True)
        release.wait(15)

    try:
        with pytest.raises(folder_health.FolderTimeout):
            folder_health.read_folder_sync(target, write, timeout=.2)
        _error(_create(client, target, headers), 'folder_silent_unchanged')
        change = {'folder_path': str(target), 'display_name': 'must not land'}
        _error(client.patch(f'/api/projects/{project}', json=change, headers=headers), 'folder_silent_unchanged')
        assert client.get(f'/api/projects/{project}').get_json()['display_name'] == 'other'
    finally:
        release.set()
    _wait_for_release(target)


def _wait_for_release(folder):
    for _ in range(100):
        if folder_health.folder_silence(folder) is None:
            return
        threading.Event().wait(.02)
    pytest.fail('worker did not release the folder')


def test_late_validation_cannot_lock_or_commit_over_a_newer_change(tmp_path, monkeypatch):
    client, headers = _client()
    project = _create(client, tmp_path, headers).get_json()['id']
    route = f'/api/projects/{project}'
    target = tmp_path / 'new'
    target.mkdir()
    entered, release = threading.Event(), threading.Event()
    resolve = projects_service._resolve_folder

    def slow(path):
        if path == str(target):
            entered.set()
            release.wait(8)
        return resolve(path)

    monkeypatch.setattr(projects_service, '_resolve_folder', slow)
    try:
        change = {'folder_path': str(target), 'display_name': 'stale'}
        _error(client.patch(route, json=change, headers=headers), 'folder_silent_unchanged')
        assert entered.is_set()
        assert client.patch(route, json={'display_name': 'later'}, headers=headers).status_code == 200
    finally:
        release.set()
    _wait_for_release(target)
    row = client.get(route).get_json()
    assert row['display_name'] == 'later' and Path(row['folder_path']) == tmp_path.resolve()


@pytest.mark.asyncio
async def test_skill_spawn_does_not_touch_the_project_on_the_loop(tmp_path, monkeypatch):
    loop_thread = threading.current_thread()
    original, popen = os.path.isdir, subprocess.Popen
    hits = []

    def check(path):
        if path == str(tmp_path):
            hits.append(threading.current_thread().name)
            assert threading.current_thread() is not loop_thread
        return original(path)

    def spawn(*args, **kwargs):
        assert kwargs.get('cwd') != str(tmp_path)
        return popen(*args, **kwargs)

    monkeypatch.setattr(os.path, 'isdir', check)
    monkeypatch.setattr(subprocess, 'Popen', spawn)
    script = 'import os,json;print(json.dumps(dict(ok=True,cwd=os.getcwd())))'
    out = await skills._run_askill(sys.executable, ['-I', '-c', script], cwd=str(tmp_path))
    assert hits and Path(out['cwd']) == tmp_path.resolve()


@pytest.mark.parametrize('action, silent, expected', [
    ('denied', False, 'askill_no_output'),
    ('update', False, 'askill_timeout'),
    ('update', True, 'outcome_unknown'),
    ('check', True, 'folder_silent'),
    ('remove', True, 'folder_silent_unchanged'),  # list before removal, not the actual remove
])
def test_command_failure_checks_folder_once_without_replay(tmp_path, monkeypatch, action, silent, expected):
    client, headers = _client()
    folder = tmp_path / 'skill-project'
    folder.mkdir()
    project = _create(client, folder, headers).get_json()['id']
    expected_dir = str(folder.resolve())
    commands, probes = [], []
    release = threading.Event()
    isdir = os.path.isdir

    async def run(*, command, cwd, **_):
        assert cwd == expected_dir
        commands.append(command[1])
        if action == 'denied':
            line = watch_worker.encode_watch_worker_error('supervisorFailed', cwd, spawn_errno=13)
            return command_runner.SupervisedCommandResult(1, '', line, False)
        return command_runner.SupervisedCommandResult(124, '', '', True)

    def check(path):
        if commands and path == expected_dir:
            probes.append(threading.current_thread().name)
            if silent:
                release.wait(5)
        return isdir(path)

    async def short_read(root, op, **kwargs):
        return await folder_health.read_folder(root, op, timeout=.3, **kwargs)

    monkeypatch.setattr(skills, 'read_folder', short_read)
    monkeypatch.setattr(api, 'resolve_cli_path', lambda name: sys.executable)
    monkeypatch.setattr(command_runner, 'run_supervised_command', run)
    monkeypatch.setattr(os.path, 'isdir', check)
    query = f'?scope=project&project_id={project}'
    try:
        if action in ('check', 'denied'):
            result = client.get('/api/skills/check' + query)
        elif action == 'remove':
            result = client.delete('/api/skills/demo' + query, headers=headers)
        else:
            body = {'name': 'demo', 'project_id': project}
            result = client.post('/api/skills/update', json=body, headers=headers)
            if silent:
                _error(client.post('/api/skills/update', json=body, headers=headers), 'outcome_unknown')
        assert commands == [{'remove': 'list', 'denied': 'check'}.get(action, action)]
        assert probes == ['folder-read']
        if silent:
            _error(result, expected)
        else:
            assert result.status_code == 200
            error = result.get_json()['error']
            assert error['code'] == expected
            assert expected_dir not in error['message'] and 'AVIBE_WATCH_WORKER_ERROR' not in error['message']
    finally:
        release.set()


@pytest.mark.asyncio
async def test_stuck_tree_drain_cannot_hold_the_request(tmp_path, monkeypatch):
    cancelled, release = asyncio.Event(), asyncio.Event()

    async def stuck(**kwargs):
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            raise

    monkeypatch.setattr(command_runner, 'run_supervised_command', stuck)
    try:
        with pytest.raises(skills.SkillsError) as error:
            await asyncio.wait_for(skills._run_askill(sys.executable, ['check'], cwd=str(tmp_path), timeout=.01), 8)
        assert error.value.code == 'askill_timeout' and cancelled.is_set()
    finally:
        release.set()
        await asyncio.sleep(0)


def test_full_disk_preserves_instructions_and_reports_reason_without_a_path(tmp_path, monkeypatch):
    client, headers = _client()
    project = _create(client, tmp_path, headers).get_json()['id']
    target = tmp_path / 'AGENTS.md'
    target.write_bytes(b'old')
    claude = tmp_path / 'CLAUDE.md'
    claude.write_bytes(b'legacy')

    def full(fd):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(target))

    monkeypatch.setattr(os, 'fsync', full)
    response = client.put(f'/api/projects/{project}/agents-md', json={'content': 'new'}, headers=headers)
    assert target.read_bytes() == b'old' and claude.read_bytes() == b'legacy'
    assert response.status_code == 507
    message = response.get_json()['error']['message']
    assert os.strerror(errno.ENOSPC).lower() == message.lower()
    assert not list(tmp_path.glob('.avibe-*.tmp'))


@pytest.mark.skipif(os.name == 'nt', reason='creating a link may need elevation')
def test_expired_save_does_not_replace_claude_late(tmp_path, monkeypatch):
    client, headers = _client()
    project = _create(client, tmp_path, headers).get_json()['id']
    claude = tmp_path / 'CLAUDE.md'
    claude.write_text('original')
    entered, release = threading.Event(), threading.Event()
    symlink = os.symlink

    def slow(*args, **kwargs):
        symlink(*args, **kwargs)
        entered.set()
        release.wait(8)

    monkeypatch.setattr(os, 'symlink', slow)
    monkeypatch.setattr(file_browser_work, '_STEP_SECONDS', .3)
    url = f'/api/projects/{project}/agents-md'
    try:
        res = client.put(url, json={'content': 'saved', 'symlink': True}, headers=headers)
        assert entered.is_set()
        _error(res, 'outcome_unknown')
        _error(client.put(url, json={'content': 'again'}, headers=headers), 'outcome_unknown')
        assert folder_health.folder_silence(tmp_path) is not None
        claude.write_text('later')
    finally:
        release.set()
    _wait_for_release(tmp_path)
    assert client.get(url).get_json()['content'] == 'saved'
    assert not claude.is_symlink() and claude.read_text() == 'later'
