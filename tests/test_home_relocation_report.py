"""The relocation audit must be observational, including the first import in a fresh interpreter."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

import pytest

from config import paths
from config.home_record import note_service_home
from core.scheduled_tasks import ScheduledTaskStore
from storage import home_relocation_report as report, media_service, projects_service
from storage.db import dispose_cached_sqlite_engines
from storage.home_relocation import relocate_home_stores
from tests.test_home_relocation import standalone, stopped  # noqa: F401 -- shared fixture


def backup(home):
    directory = home.parent / 'static'
    directory.mkdir()
    path = directory / 'snapshot #1 %.sqlite'
    dispose_cached_sqlite_engines()
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db, closing(sqlite3.connect(path)) as copy:
        db.backup(copy)
    return path


def listing(root):
    return {path: (path.stat().st_size, path.stat().st_mtime_ns) for path in (root, *root.rglob('*'))}


def test_cold_command_is_immutable_and_does_not_create_home_files(stopped):
    home, _ = stopped
    sid = standalone('do not print this sentence', str(home.parent / 'external/project'))
    path = backup(home)
    data = path.read_bytes()
    before = listing(home), listing(path.parent)
    result = subprocess.run([sys.executable, '-B', '-m', 'storage.home_relocation_report', '--database', str(path)],
                            capture_output=True, text=True, check=True)
    assert not result.stderr
    assert result.stdout.splitlines()[-1] == 'home-relocation-report: former_roots=0 would_rewrite=0 home_shaped_elsewhere=0'
    assert 'other_absolute 1 ' + json.dumps(str(Path(*(home.parent / 'external/project').parts[:4]))) in result.stdout
    assert 'do not print this sentence' not in result.stdout and sid not in result.stdout
    assert path.read_bytes() == data and (listing(home), listing(path.parent)) == before
    assert not (home / 'state/home-location.json').exists()


def test_read_only_uri_and_no_startup_work(stopped, monkeypatch, capsys):
    home, _ = stopped
    path = backup(home)
    empty = home.parent / 'empty'
    empty.mkdir()
    monkeypatch.setenv('AVIBE_HOME', str(empty))
    connect = sqlite3.connect
    opened = []
    def guard(database, **kwargs):
        assert kwargs['uri'] and database == path.as_uri() + '?mode=ro&immutable=1'
        db = connect(database, **kwargs)
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            db.execute('CREATE TABLE forbidden (id INTEGER)')
        opened.append(database)
        return db
    def forbidden(*args, **kwargs):
        pytest.fail('unexpected mutation or background work')
    monkeypatch.setattr(sqlite3, 'connect', guard)
    monkeypatch.setattr(os, 'mkdir', forbidden)
    monkeypatch.setattr('threading.Thread.start', forbidden)
    monkeypatch.setattr(subprocess, 'Popen', forbidden)
    assert report.main(['--database', str(path)]) == 0
    assert len(opened) == 1 and not list(empty.iterdir())
    assert 'would_rewrite=0' in capsys.readouterr().out


def values(database):
    with closing(sqlite3.connect(database)) as db:
        def read(sql):
            return db.execute(sql).fetchall()
        columns = {
            'scope_settings.workdir': read('SELECT workdir FROM scope_settings ORDER BY scope_id'),
            'media_objects.local_path': read('SELECT local_path FROM media_objects ORDER BY token'),
        }
        for table, plain, keys in [('agent_sessions', 'workdir', ['project_base']),
                                   ('run_definitions', 'cwd', ['session_workdir', 'session_settings_snapshot.workdir',
                                                               'watch_target.state_dir'])]:
            columns[f'{table}.{plain}'] = read(f'SELECT {plain} FROM {table} ORDER BY id')
            for key in keys:
                columns[f'{table}.metadata_json.{key}'] = read(f"SELECT json_extract(metadata_json, '$.{key}') FROM {table} ORDER BY id")
    columns['runtime.default_cwd'] = [json.loads(paths.get_config_path().read_bytes())['runtime']['default_cwd']]
    return columns


@pytest.mark.parametrize('recorded', [True, False])
def test_prediction_matches_real_first_start_on_separate_copy(stopped, monkeypatch, capsys, recorded):
    home, cfg = stopped
    if recorded:
        note_service_home()
    cwd = str(home / 'project')
    sid = standalone('with record' if recorded else 'without')
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db, db:
        db.execute("UPDATE agent_sessions SET metadata_json=json_set(metadata_json,'$.project_base',?) WHERE id=?", (cwd, sid))
    tasks = ScheduledTaskStore()
    try:
        tasks.add_task(session_key='', session_id=sid, prompt='', schedule_type='cron', cron='0 1 * * *', timezone_name='UTC',
                       cwd=cwd, command=['do-not-disclose'], metadata={'session_workdir': cwd,
                       'session_settings_snapshot': {'workdir': cwd}, 'watch_target': {'kind': 'job', 'state_dir': cwd}})
        with tasks._sqlite.engine.begin() as conn:
            projects_service.create_project(conn, cwd, 'private project')
            token = media_service.register(conn, scope_id=None, session_id=sid, kind='file', source='agent_reply',
                                           local_path=str(home / 'attachments/avibe' / sid / 'image.png'))
    finally:
        tasks._sqlite.close()
    database = backup(home)
    new = home.rename(home.with_name('new'))
    monkeypatch.setenv('AVIBE_HOME', str(new))
    before = listing(new), listing(database.parent)
    assert report.main(['--database', str(database)]) == 0
    output = capsys.readouterr().out
    assert before == (listing(new), listing(database.parent))
    assert 'former_root ' + json.dumps(str(home)) in output
    assert token not in output and 'do-not-disclose' not in output and 'private project' not in output
    predictions = {key: int(n) for key, n in re.findall(r'^(\S+) would_rewrite=(\d+)', output, re.M)}
    original = values(database)
    note_service_home()
    relocate_home_stores(cfg)
    actual = values(paths.get_sqlite_state_path())
    changes = {key: sum(a != b for a, b in zip(rows, actual[key], strict=True)) for key, rows in original.items()}
    assert len(changes) == 9 and all(changes.values())
    assert predictions == changes
    assert f'former_roots=1 would_rewrite={sum(changes.values())}' in output.splitlines()[-1]
    assert 'would change: yes' in output


def test_selected_alias_malformed_metadata_and_foreign_tails(stopped, monkeypatch, capsys):
    home, _ = stopped
    sid = standalone('alias')
    alias = home.with_name('alias')
    alias.symlink_to(home, target_is_directory=True)
    foreign = home.with_name('unproved')
    for n, tail in enumerate(('bots/writer', 'main/owner', 'show/ses_main', 'attachments/avibe/x', 'state/agent_core/jobs')):
        standalone(str(n), str(foreign / tail))
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db, db:
        db.execute('UPDATE agent_sessions SET workdir=?, metadata_json=? WHERE id=?',
                   (str(alias / 'show' / sid), '{private invalid', sid))
    path = backup(home)
    monkeypatch.setenv('AVIBE_HOME', str(alias))
    assert report.main(['--database', str(path)]) == 0
    output = capsys.readouterr().out
    assert 'private invalid' not in output
    assert 'agent_sessions.workdir would_rewrite=0 present=1 former=0 other_absolute=5' in output
    assert re.search(r'agent_sessions.metadata_json.project_base .*unparseable_json=1', output)
    assert 'home_shaped_elsewhere 5 ' + json.dumps(str(foreign)) in output
    assert output.splitlines()[-1] == 'home-relocation-report: former_roots=0 would_rewrite=0 home_shaped_elsewhere=5'


@pytest.mark.parametrize('suffix', ['-wal', '-journal'])
def test_nonempty_sidecar_cannot_certify_an_immutable_copy(stopped, capsys, suffix):
    home, _ = stopped
    path = backup(home)
    sidecar = path.with_name(path.name + suffix)
    sidecar.write_bytes(b'uncheckpointed')
    before = listing(path.parent)
    assert report.main(['--database', str(path)]) != 0
    assert capsys.readouterr().out.splitlines()[-1].startswith('home-relocation-incomplete:')
    assert listing(path.parent) == before
    sidecar.write_bytes(b'')
    assert report.main(['--database', str(path)]) == 0


def test_budget_interrupts_sqlite_and_never_emits_a_success_line(stopped, monkeypatch, capsys):
    home, _ = stopped
    standalone('partial')
    path = backup(home)
    # The recursive aggregate produces no rows between entry and completion.
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('ALTER TABLE media_objects RENAME TO old_media')
        db.execute('CREATE VIEW media_objects AS WITH RECURSIVE n(i) AS (VALUES(0) UNION ALL SELECT i+1 FROM n WHERE i<1000) '
                   'SELECT max(i) AS local_path FROM n')
    now = report.monotonic()
    connect = sqlite3.connect
    def opening(*args, **kwargs):
        db = connect(*args, **kwargs)
        def trace(statement):
            nonlocal now
            if 'FROM media_objects' in statement:
                now += 121
        db.set_trace_callback(trace)
        return db
    monkeypatch.setattr(sqlite3, 'connect', opening)
    monkeypatch.setattr(report, 'monotonic', lambda: now)
    assert report.main(['--database', str(path)]) != 0
    output = capsys.readouterr().out
    assert 'budget expired' in output and 'home-relocation-report:' not in output
    assert 'agent_sessions.workdir would_rewrite=0 present=1' in output
