"""Registry positions for tests that span the one-way device migration."""
from contextlib import closing, contextmanager
from functools import lru_cache
from pathlib import Path
import shutil
import json
import subprocess
import sqlite3
from uuid import uuid4


PARENT = '20261201_0106'


def installed_head():
    from alembic.script import ScriptDirectory
    from storage.migrations import alembic_config

    return ScriptDirectory.from_config(alembic_config()).get_current_head()


@lru_cache(maxsize=1)
def _released_model():
    """Only the model declarations from the pinned 0106 release, not a released binary proof."""
    from types import ModuleType

    root = Path(__file__).resolve().parents[2]
    commit = 'c9bc6cdb239cc749e1056611124225b243289bbf'  # v3.2.11
    source = subprocess.check_output(['git', 'show', f'{commit}:storage/models.py'], cwd=root)
    module = ModuleType('released_0106_models')
    exec(compile(source, 'v3.2.11:storage/models.py', 'exec'), module.__dict__)
    return module


def parent_model_for_fault_graph(monkeypatch):
    """Match validation and the empty-import query to the historical graph under test."""
    from storage import models, vault_service

    released = _released_model()
    monkeypatch.setattr(models, 'metadata', released.metadata)
    monkeypatch.setattr(vault_service, 'vault_requests', released.vault_requests)


def install_parent_writer(monkeypatch, root, *, through_cut=False):
    """Give source controls a matched epoch-3 writer or the original one-way cut."""
    from storage import importer, migrations

    graph = root / 'parent-writer-alembic'
    versions = graph / 'versions'
    versions.mkdir(parents=True)
    installed = migrations._script_directory(migrations.alembic_config())
    from storage.device_migration_target import device_boundary
    tip = device_boundary(installed).revision if through_cut else PARENT
    for rev in installed.iterate_revisions(tip, 'base'):
        shutil.copyfile(rev.path, versions / Path(rev.path).name)
    shutil.copyfile(migrations.alembic_dir() / 'env.py', graph / 'env.py')
    parent_model_for_fault_graph(monkeypatch)
    monkeypatch.setattr(migrations, 'alembic_dir', lambda: graph)
    importer._installed_schema_revision.cache_clear()
    importer._installed_schema_epoch.cache_clear()


@contextmanager
def parent_writer_context(monkeypatch, root):
    """Do not let a retained source writer's graph survive into real service preparation."""
    from storage import importer
    from storage.db import dispose_cached_sqlite_engines

    with monkeypatch.context() as released:
        install_parent_writer(released, root)
        try:
            yield
        finally:
            dispose_cached_sqlite_engines()
            importer.reset_ensured_sqlite_state()
            importer._installed_schema_revision.cache_clear()
            importer._installed_schema_epoch.cache_clear()


def seed_empty_predecessor(db: Path, *, test_root: Path):
    """Seed the released empty import at its exact revision, without an application open."""
    from storage.migrations import run_migrations

    db.resolve().relative_to(test_root.resolve())
    assert not db.exists() and not db.is_symlink()
    run_migrations(db, revision=PARENT)
    with closing(sqlite3.connect(db)) as conn, conn:
        assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(PARENT,)]
        assert conn.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone() == ('3',)
        # Today's migration env records newborn origin. A released installation
        # predates that marker, even if it had no settings, chats or devices.
        conn.execute("DELETE FROM state_meta WHERE key='device.storage.new-registry.v1'")
        now = '2026-12-01T00:00:00+00:00'
        conn.executemany('INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?)', [
            ('migrations.vault_provision_expiry.v1', 'true', now),
            ('runtime_settings_revision', json.dumps({'revision': uuid4().hex}), now),
            ('json_import_completed_at', json.dumps(now), now),
            ('background_json_import_completed_at', json.dumps(now), now),
        ])
    return db
