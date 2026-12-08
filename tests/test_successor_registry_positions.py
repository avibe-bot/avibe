"""Exercise the same three home positions under the installed or a synthetic head."""
import sqlite3
from contextlib import closing

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from storage import importer, migrations
from tests.fixtures.device_fresh_paired import started_pair
from tests.fixtures.post_cut_graph import NEXT
from tests.fixtures.registry_positions import PARENT, installed_head, seed_empty_predecessor


pytestmark = [pytest.mark.no_sqlite_template,
              pytest.mark.parametrize('registry_shape', ['installed', 'table', 'column'], indirect=True)]


def stamp(db):
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        return conn.execute('SELECT version_num FROM alembic_version').fetchall()


def test_absent_registry_opens_at_installed_head(tmp_path, monkeypatch, registry_shape):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'fresh'))
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    registry = paths.get_sqlite_state_path()
    assert not registry.exists()
    importer.ensure_sqlite_state()
    expected = installed_head() if registry_shape == 'installed' else NEXT
    assert stamp(registry) == [(expected,)]


def test_existing_registry_crosses_only_in_service_preparation(tmp_path, monkeypatch, registry_shape):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'released'))
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    registry = seed_empty_predecessor(paths.get_sqlite_state_path(), test_root=tmp_path)
    assert stamp(registry) == [(PARENT,)]
    from storage.models import metadata
    with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as conn:
        assert conn.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone() == ('3',)
        # On an installed graph the cut alone adds no required application columns.
        # Compare model declarations to physical columns, not the admission routine under test.
        missing = any(set(t.columns.keys()) - {row[1] for row in conn.execute('SELECT * FROM pragma_table_info(?)', (t.name,))}
                      for t in metadata.tables.values())
    if registry_shape != 'installed':
        assert missing
    if missing:
        with pytest.raises(migrations.ServiceUpdatePending):
            importer.ensure_sqlite_state()
    else:
        importer.ensure_sqlite_state()
    assert stamp(registry) == [(PARENT,)]
    expected = installed_head() if registry_shape == 'installed' else NEXT
    with started_pair(monkeypatch, V2Config.default(), test_root=tmp_path):
        assert stamp(registry) == [(expected,)]
