"""Exercise the same three home positions under the installed or a synthetic head."""
import sqlite3
from contextlib import closing

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from storage import importer, migrations
from tests.fixtures.device_fresh_paired import started_pair
from tests.fixtures.registry_positions import PARENT, installed_head, seed_empty_predecessor


pytestmark = pytest.mark.no_sqlite_template


def stamp(db):
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        return conn.execute('SELECT version_num FROM alembic_version').fetchall()


def test_absent_registry_opens_at_installed_head(tmp_path, monkeypatch):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'fresh'))
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    registry = paths.get_sqlite_state_path()
    assert not registry.exists()
    importer.ensure_sqlite_state()
    assert stamp(registry) == [(installed_head(),)]


def test_existing_registry_crosses_only_in_service_preparation(tmp_path, monkeypatch):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'released'))
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    registry = seed_empty_predecessor(paths.get_sqlite_state_path(), test_root=tmp_path)
    assert stamp(registry) == [(PARENT,)]
    from storage.device_migration_target import device_boundary
    graph = migrations._script_directory(migrations.alembic_config(registry))
    with closing(sqlite3.connect(registry)) as conn:
        incomplete = migrations._compatible_schema_problem(conn, script=graph) is not None
    if incomplete:
        with pytest.raises(migrations.ServiceUpdatePending):
            importer.ensure_sqlite_state()
    else:
        importer.ensure_sqlite_state()
    assert stamp(registry) == [(device_boundary(graph).down_revision,)]
    with started_pair(monkeypatch, V2Config.default(), test_root=tmp_path):
        assert stamp(registry) == [(installed_head(),)]
