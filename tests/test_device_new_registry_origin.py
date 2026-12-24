"""The first registry stamp cannot escape a crash without its origin marker."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from config import paths
from tests.test_device_health_release_compat import phone_env
from vibe import device_cutover_processes, runtime


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('edge', ['empty-file', 'empty-version-table', 'initial-ddl', 'first-stamp'])
def test_first_creation_cannot_adopt_orphan_after_crash(tmp_path, monkeypatch, released_device_data, edge):
    import main
    home = tmp_path / 'home'
    home.mkdir()
    env = phone_env(home)
    monkeypatch.setenv('AVIBE_HOME', env['AVIBE_HOME'])
    released_device_data()
    main_db = paths.get_sqlite_state_path()
    private = paths.get_mobile_sqlite_path()
    before = private.read_bytes()
    assert main_db.resolve().is_relative_to(home.resolve()) and not main_db.exists()
    if edge == 'empty-file':
        main_db.touch()
    else:
        code = '''
import os, sys, main
from types import SimpleNamespace
from sqlalchemy import event
from sqlalchemy.engine import Engine
edge = sys.argv[1]
@event.listens_for(Engine, 'after_cursor_execute')
def interrupt(conn, cursor, statement, *unused):
    sql = ' '.join(statement.lower().split())
    if ((edge == 'empty-version-table' and sql.startswith('create table alembic_version')) or
        (edge == 'initial-ddl' and sql.startswith('create table scopes')) or
        (edge == 'first-stamp' and sql.startswith('insert into alembic_version'))):
        os._exit(71)
with main._shipping_preparation() as prepare:
    prepare(SimpleNamespace(platform='avibe'))
'''
        result = subprocess.run([sys.executable, '-c', code, edge], cwd=Path(main.__file__).resolve().parent,
                                env=env, timeout=40)
        assert result.returncode == 71
        # Only the private build may contain Alembic's empty version table,
        # even if its first INSERT was already executed. Do not create main here.
        assert not main_db.exists()
        prefix = f'.{main_db.name}.building-'
        stage, = main_db.parent.glob(prefix + '?' * 32)
        with closing(sqlite3.connect(stage.as_uri() + '?mode=rw', uri=True)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == []
            assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='state_meta'").fetchone()
    monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])
    try:
        with main._shipping_preparation() as prepare:
            prepare(SimpleNamespace(platform='avibe'))
        assert prepare.device_storage.state == 'unusable' and not getattr(prepare, 'device_staged_generation', None)
        assert private.read_bytes() == before
        assert not list(main_db.parent.glob(f'.{main_db.name}.building-*'))
        with closing(sqlite3.connect(main_db)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchone()[0]
            assert db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.new-registry.v1'").fetchone() == ('true',)
    finally:
        runtime.release_service_instance_lock()
