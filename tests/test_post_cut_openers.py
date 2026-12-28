"""An empty registry belongs to its first opener; an existing one belongs to service preparation."""
from contextlib import closing, contextmanager, nullcontext
import json
import logging
import os
import sqlite3
import subprocess
import sys

import pytest

from config import paths
from storage import importer, migrations
from tests.fixtures.post_cut_graph import NEXT, successor  # noqa: F401
from vibe import runtime

pytestmark = pytest.mark.no_sqlite_template
PARENT = '20261201_0106'
EN = 'The Avibe service is still running the previous version, so this command did not run. It will work once the service has restarted. If you are an Agent, do not restart Avibe yourself: wait and try again, or tell the user.'
ZH = 'Avibe 服务还在运行旧版本，这条命令没有执行；服务重启后即可使用。如果你是 Agent，不要自行重启 Avibe：稍后再试，或告诉用户。'


def _stamp():
    with closing(sqlite3.connect(paths.get_sqlite_state_path().as_uri() + '?mode=ro', uri=True)) as conn:
        return conn.execute('SELECT version_num FROM alembic_version').fetchone()[0]


def _start(monkeypatch, caplog):
    import main
    from config.v2_config import V2Config
    from vibe import device_cutover_handoff as handoff

    try:
        # The real holder (when used) has already exited. No unrelated host process
        # belongs to this home. Keep the census and all startup decisions real.
        with monkeypatch.context() as census, caplog.at_level(logging.INFO, logger=handoff.__name__):
            census.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
            with main._shipping_preparation() as prepare:
                prepare(V2Config.default())
                return prepare.device_storage.state
    finally:
        runtime.release_service_instance_lock()


@contextmanager
def _holder():
    from tests.fixtures.device_test_helpers import reap_child
    child = 'from vibe import runtime; runtime.acquire_service_instance_lock(); print("held", flush=True); input()'
    with subprocess.Popen([sys.executable, '-c', child], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
        try:
            assert process.stdout.readline().strip() == 'held'
            yield
        finally:
            reap_child(process)


@pytest.mark.parametrize('opener', ['cli', 'page', 'ensure'])
@pytest.mark.parametrize('orphan', [False, True])
def test_first_open_at_head_then_service(successor, opener, orphan, monkeypatch, caplog):
    from vibe import api, cli

    successor()
    private = paths.get_sqlite_state_path().parent / 'mobile/mobile.sqlite3'
    if orphan:
        private.parent.mkdir(parents=True, exist_ok=True)
        private.write_bytes(b'orphan private store')
        inode = private.stat().st_ino
    # Even a first service that has its lifetime lock, but has not created a
    # registry yet, does not change which schema the first opener creates.
    with _holder():
        if opener == 'ensure':
            importer.ensure_sqlite_state()
        elif opener == 'page':
            api._vault_engine()
        else:
            cli._open_vault_engine().dispose()
    assert _stamp() == NEXT
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db:
        assert json.loads(db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()[0])['phase'] == 'uninspected'
        assert db.execute("SELECT 1 FROM state_meta WHERE key='device.storage.new-registry.v1'").fetchone()
    if orphan:
        assert (private.stat().st_ino, private.read_bytes()) == (inode, b'orphan private store')
    else:
        assert not private.exists()
    assert _start(monkeypatch, caplog) == ('unusable' if orphan else 'ready')


def _released_parent(tmp_path):
    from alembic import command
    from scripts import migration_release_guard as guard
    db = paths.get_sqlite_state_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    versions = guard.extract_released_versions('v3.2.11', tmp_path / 'tag')
    command.upgrade(guard._alembic_config(db, versions), 'head')
    assert _stamp() == PARENT


@pytest.mark.parametrize('held', [False, True])
def test_admission_and_command_on_released_home(tmp_path, monkeypatch, successor, held, capsys, caplog):
    from tests.scenarios.permissions.test_cli_invocation_authority import _caller_env
    from scripts.migration_release_openers import seed_released_binding
    from storage.db import dispose_cached_sqlite_engines
    from vibe import cli, ui_server

    _released_parent(tmp_path)
    needs_schema = seed_released_binding(paths.get_sqlite_state_path())
    with _holder() if held else nullcontext():
        # Today's head needs no more than the released parent (until the fixture is installed).
        if not needs_schema:
            importer.ensure_sqlite_state()
        assert _stamp() == PARENT
        successor()
        importer.reset_ensured_sqlite_state()
        dispose_cached_sqlite_engines()
        dispatch = []
        for name, function in [('restart', '_cmd_restart_with_delay'), ('upgrade', 'cmd_upgrade'), ('stop', 'cmd_stop'),
                               ('start', 'cmd_start'), ('status', 'cmd_status')]:
            monkeypatch.setattr(cli, function, lambda *a, _name=name, **kw: dispatch.append(_name) or 0)
            for role in (None, 'member', 'owner'):
                with monkeypatch.context() as caller:
                    for key, value in _caller_env(role, instance_id='fixture').items():
                        caller.setenv(key, value)
                    caller.setattr(sys, 'argv', ['vibe', name])
                    with pytest.raises(SystemExit) as outcome:
                        cli.main()
                    assert outcome.value.code == 0 and dispatch.pop() == name
        _startup_boundaries(monkeypatch)
        monkeypatch.setattr(sys, 'argv', ['vibe', 'data', 'query', '--sql', 'SELECT 1 AS answer'])
        capsys.readouterr()
        before = paths.get_sqlite_state_path().read_bytes()
        with pytest.raises(SystemExit) as outcome:
            cli.main()
        assert outcome.value.code == 1
        assert json.loads(capsys.readouterr().err) == {'schema_version': 1, 'ok': False, 'kind': 'error',
            'code': 'service_update_pending', 'error': EN, 'execution': 'not_executed'}
        for lang, text in [('zh-CN', ZH), ('en', EN)]:
            response = ui_server.app.test_client().get('/api/vault/secrets', headers={'Accept-Language': lang})
            assert response.status_code == 409, response.get_json()
            assert response.get_json()['error'] == {'code': 'service_update_pending', 'message': text}
        assert _stamp() == PARENT and paths.get_sqlite_state_path().read_bytes() == before
    _start(monkeypatch, caplog)
    assert _stamp() == NEXT
    with pytest.raises(SystemExit) as outcome:
        cli.main()
    assert outcome.value.code == 0 and json.loads(capsys.readouterr().out)['ok']


def _startup_boundaries(monkeypatch):
    from vibe import restart_supervisor, ui_server

    class ReachedLaunch(Exception):
        pass

    def reached(*args, **kwargs):
        raise ReachedLaunch

    with monkeypatch.context() as boundary:
        boundary.setattr(runtime, 'claim_desktop_runtime_start', lambda **kw: None)
        boundary.setattr(runtime, 'start_service', reached)
        with pytest.raises(ReachedLaunch):
            restart_supervisor._start_runtime_processes(start_ui=False)
        # Run startup through configuration and up to binding, without launching
        # monitors, changing process limits, opening a socket or serving requests.
        from vibe import process_limits
        boundary.setattr(process_limits, 'raise_open_file_limit', lambda: None)
        boundary.setattr(ui_server, '_configure_ui_logging', lambda *_: None)
        boundary.setattr(ui_server, '_start_instance_address', lambda: None)
        boundary.setattr(ui_server, '_start_remote_monitors', lambda *a, **kw: None)
        boundary.setattr(ui_server, '_bind_ui_sockets', reached)
        with pytest.raises(ReachedLaunch):
            ui_server.run_ui_server('127.0.0.1', 0)


@pytest.mark.parametrize('existing', [False, True])
def test_interrupted_creation_only_leaves_a_predecessor_for_an_existing_file(successor, monkeypatch, caplog, existing):
    from tests.fixtures.device_test_helpers import reap_child
    # Gate after the real first stage commits. Kill it before its recursive
    # migration call, not while we merely hold a test-created file lock.
    prog = '''from storage import migrations, importer
original = migrations.command.upgrade
def gate(cfg, target):
    original(cfg, target)
    print(target, flush=True)
    input()
migrations.command.upgrade = gate
importer.ensure_sqlite_state()'''
    private = paths.get_sqlite_state_path().parent / 'mobile/mobile.sqlite3'
    private.parent.mkdir(parents=True, exist_ok=True)
    private.write_bytes(b'original')
    path = paths.get_sqlite_state_path()
    if existing:
        path.touch()
    inode = private.stat().st_ino
    with subprocess.Popen([sys.executable, '-c', prog], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as p:
        try:
            assert p.stdout.readline().strip() == PARENT
            p.kill()
        finally:
            reap_child(p)
    successor()
    if existing:
        with pytest.raises(migrations.ServiceUpdatePending, match='The Avibe service is still running the previous version'):
            importer.ensure_sqlite_state()
        assert _stamp() == PARENT
    else:
        assert not path.exists() and list(path.parent.glob(f'.{path.name}.building-*'))
        migrations.preflight_database(path, read_only=True)  # Desktop precheck
        importer.ensure_sqlite_state()
        assert _stamp() == NEXT and not list(path.parent.glob(f'.{path.name}.building-*'))
    assert _start(monkeypatch, caplog) == 'unusable' and _stamp() == NEXT
    assert (private.stat().st_ino, private.read_bytes()) == (inode, b'original')


def test_below_parent_transaction_reports_pending(successor):
    migrations.run_migrations(revision='20261201_0105')
    successor()
    with pytest.raises(migrations.ServiceUpdatePending) as caught:
        migrations.run_migrations()
    assert str(caught.value) == EN
