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


def assert_refusal_preserved_database(db: Path, before):
    """Observe without opening SQLite. Only an empty WAL and its SHM index may appear."""
    after = sqlite_file_snapshot(db)
    assert after[db.name] == before[db.name], db
    for family in (before, after):
        assert db.name + '-journal' not in family, db
        assert family.get(db.name + '-wal', b'') == b'', db


def _schema_inventory(path: Path, revision: str):
    # 0107 renames these two tables. Neither rename adds an ordinary application
    # table; columns subsequently added to either still have to be compared.
    renames = {'device_sealed_system_schedule_operations': 'system_schedule_operations',
               'device_sealed_system_schedule_attempts': 'system_schedule_attempts'}
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(revision,)]
        return {(renames.get(table, table), column) for table, column in db.execute(
            "SELECT t.name, c.name FROM sqlite_schema AS t JOIN pragma_table_xinfo(t.name) AS c "
            "WHERE t.type='table' AND t.name NOT GLOB 'sqlite_*'"
        )}


@lru_cache(maxsize=8)
def _installed_schema_added(graph_dir: Path, head: str) -> bool:
    from storage.migrations import run_migrations

    # Distinct fresh databases; never migrate the subject to determine what it should do.
    # Cache by graph location as well as stamp: test graphs can share revision IDs.
    with TemporaryDirectory(prefix='avibe-admission-inventory-') as root:
        parent_db, head_db = (Path(root) / name for name in ('parent.sqlite', 'head.sqlite'))
        run_migrations(parent_db, revision=PARENT)
        run_migrations(head_db, revision=head)
        return bool(_schema_inventory(head_db, head) - _schema_inventory(parent_db, PARENT))


def _assert_parent_stamp(path: Path):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(PARENT,)]


def parent_missing_application_schema(path: Path, *, shape='installed') -> bool:
    _assert_parent_stamp(path)
    return parent_should_refuse(shape)


def parent_should_refuse(shape) -> bool:
    """Expected refusal from the fixture contract, without opening the subject."""
    from storage.migrations import alembic_dir

    if shape == 'installed':
        return _installed_schema_added(alembic_dir().resolve(), installed_head())
    return {'table': True, 'column': True, 'index': False, 'data': False}[shape]


@contextmanager
def ordinary_parent_open(path: Path, *, shape='installed', unchanged=(), first_open=False):
    from storage.migrations import ServiceUpdatePending
    import pytest

    if parent_should_refuse(shape):
        # A read-only stamp check can create sidecars. Read the subject only AFTER
        # recording the product's physical effects; the independent oracle uses scratch DBs.
        before = {file: sqlite_file_snapshot(file) for file in unchanged}
        if first_open:
            assert before
            for file, family in before.items():
                assert set(family) == {file.name}, file
        with pytest.raises(ServiceUpdatePending) as refused:
            yield
        for file, family in before.items():
            assert_refusal_preserved_database(file, family)
        assert refused.value.code == 'service_update_pending'
        _assert_parent_stamp(path)
    else:
        _assert_parent_stamp(path)
        yield


def prepare_uninspected_main(cfg, path: Path) -> dict:
    """Run the ordinary service preparation, but not private-device preparation."""
    import main
    from config import paths
    from storage import device_cutover as cut
    from vibe import runtime

    assert path.resolve() == paths.get_sqlite_state_path().resolve()
    runtime.acquire_service_instance_lock()
    try:
        main.prepare_sqlite_state(cfg)
    finally:
        runtime.release_service_instance_lock()
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(installed_head(),)]
        record = cut._phase(db)
    assert record['phase'] == 'uninspected'
    return record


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
    from storage import message_deliveries, models, rooms, vault_service

    parent = _parent_metadata()
    monkeypatch.setattr(models, 'metadata', parent)
    monkeypatch.setattr(vault_service, 'vault_requests', parent.tables['vault_requests'])
    # A Delivery of that time had no room, and there was no topic to ask for.
    monkeypatch.setattr(message_deliveries, 'message_deliveries', parent.tables['message_deliveries'])
    monkeypatch.setattr(rooms, 'topics_of_turn', lambda conn, turn_id: [])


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
    return graph


@contextmanager
def parent_writer_context(monkeypatch, root, *, through_cut=False):
    """Do not let a retained source writer's graph survive into real service preparation."""
    from storage import importer
    from storage.db import dispose_cached_sqlite_engines

    with monkeypatch.context() as released:
        graph = install_parent_writer(released, root, through_cut=through_cut)
        try:
            yield graph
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
