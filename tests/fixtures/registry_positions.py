"""Registry positions for tests that span the one-way device migration."""
from contextlib import closing, contextmanager
from functools import lru_cache
from pathlib import Path
import shutil
import json
from tempfile import TemporaryDirectory
import sqlite3
from uuid import uuid4


PARENT = '20261201_0106'


def sqlite_file_snapshot(db: Path):
    """Capture closed fixture files without opening SQLite or checkpointing its WAL."""
    files = (db, *(db.with_name(db.name + suffix) for suffix in ('-wal', '-shm', '-journal')))
    return {path.name: path.read_bytes() for path in files if path.exists()}


def installed_head():
    from alembic.script import ScriptDirectory
    from storage.migrations import alembic_config

    return ScriptDirectory.from_config(alembic_config()).get_current_head()


@lru_cache(maxsize=1)
def _parent_metadata():
    """The installed migrations, not checkout history, define the 0106 schema."""
    from sqlalchemy import MetaData, create_engine
    from storage.migrations import run_migrations, sqlite_url

    metadata = MetaData()
    # Reflect once per test process, before any fixture prunes the installed graph.
    # Return only declarations; close all handles before removing the scratch DB.
    with TemporaryDirectory(prefix='avibe-parent-schema-') as root:
        db = Path(root) / 'parent.sqlite'
        run_migrations(db, revision=PARENT)
        engine = create_engine(sqlite_url(db))
        try:
            with engine.connect() as conn:
                assert conn.exec_driver_sql('SELECT version_num FROM alembic_version').all() == [(PARENT,)]
                metadata.reflect(bind=conn, only=lambda name, _: name != 'alembic_version')
        finally:
            engine.dispose()
    return metadata


def parent_model_for_fault_graph(monkeypatch):
    """Match validation and the empty-import query to the historical graph under test."""
    from storage import models, vault_service

    parent = _parent_metadata()
    monkeypatch.setattr(models, 'metadata', parent)
    monkeypatch.setattr(vault_service, 'vault_requests', parent.tables['vault_requests'])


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
