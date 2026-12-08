"""The real epoch-3 upgrade can prove there is no deferred import to run."""
from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace

import pytest

from storage import importer, migrations
from tests.fixtures.registry_positions import install_parent_writer
from tests.test_sqlite_migration_preflight import _snapshot

pytestmark = pytest.mark.no_sqlite_template


def _forbid(*args, **kwargs):
    pytest.fail("unpaired no-copy upgrade reached the old reserve or backup path")


@pytest.fixture
def stable_unpaired_home(tmp_path, monkeypatch):
    from config import paths
    from config.v2_config import V2Config

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    V2Config.default().save()
    db = paths.get_sqlite_state_path()
    migrations.run_migrations(db, revision="20261130_0104")
    # A started 3.2.10 home that has never paired: epoch 3, JSON imports and
    # provision cleanup done, no deferred-context receipt. No large fixture.
    with closing(sqlite3.connect(db)) as conn, conn:
        assert conn.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone() == ("3",)
        conn.executemany("INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,'now')", [
            (importer.JSON_IMPORT_MARKER, '"2026-11-30T00:00:00+00:00"'),
            (importer.BACKGROUND_IMPORT_MARKER, '"2026-11-30T00:00:00+00:00"'),
            (importer.PROVISION_EXPIRY_MARKER, "true"),
        ])
        conn.execute(
            "INSERT INTO agent_runs(id,run_type,status,metadata_json,created_at,updated_at) "
            "VALUES ('history','hook_send','completed','{}','now','now')"
        )
    return db


def _legacy_definition(db):
    payload = json.dumps({"resource_user_context": {
        "sub": "fixture-editor", "vibe_instance_role": "editor", "vibe_instance_id": "fixture-instance",
        "vibe_instance_access_source": "email", "claims_issued_at": 1_700_000_000,
    }})
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO run_definitions(id,definition_type,enabled,metadata_json,created_at,updated_at) "
            "VALUES ('legacy','scheduled',1,?,'now','now')", (payload,),
        )


def test_unpaired_stable_upgrade_is_no_copy_and_first_pairing_still_migrates(stable_unpaired_home, monkeypatch, tmp_path):
    from config.v2_config import V2Config
    from storage import migration_space, resource_access_service as resources
    from vibe.remote_access import _transition_instance_binding

    from storage.device_migration_target import device_boundary
    from vibe import runtime
    import main as service

    path = stable_unpaired_home
    graph = migrations._script_directory(migrations.alembic_config(path))
    boundary = device_boundary(graph)
    before = path.read_bytes()
    # Observe the statements actually used by the read-only preflight; all
    # three legacy probes must SEARCH their index, even without ANALYZE stats.
    statements = []
    connect = sqlite3.connect
    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn
    with monkeypatch.context() as scoped:
        install_parent_writer(scoped, tmp_path, through_cut=True)
        scoped.setattr(sqlite3, "connect", traced)
        scoped.setattr(migration_space, "plan_space", _forbid)
        scoped.setattr(migrations, "create_sqlite_migration_backup", _forbid)
        assert migrations.preflight_for_write(path).skip_snapshot
        assert path.read_bytes() == before
        result = importer.repair_sqlite_state(db_path=path, state_dir=path.parent)
        # At the original cut even this explicit non-owner cannot cross.
        migrations.run_migrations(path, move_empty=True)
    assert result.backup_attempt_id is None
    with closing(connect(path)) as conn:
        for table in ("run_definitions", "agent_runs", "message_deliveries"):
            query = next(sql for sql in statements if f"FROM {table} INDEXED BY" in sql)
            assert any(f"SEARCH {table} USING INDEX" in row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {query}"))
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (boundary.down_revision,)
        assert conn.execute("SELECT value_json FROM state_meta WHERE key=?", (resources.LEGACY_DEFERRED_CONTEXT_MIGRATION_KEY,)).fetchone() is None
    # Use the installed graph for the owning service and subsequent pairing.
    runtime.acquire_service_instance_lock()
    try:
        service.prepare_sqlite_state(V2Config.load())
    finally:
        runtime.release_service_instance_lock()
    with closing(connect(path)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (graph.get_current_head(),)
    assert not list((path.parent / "backups").glob("*/vibe.sqlite"))

    # A snapshot can be present at the first pairing after the upgrade. The
    # normal transition, not startup repair, must still bind it and seal work.
    _legacy_definition(path)
    config = V2Config.default()
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.instance_id = "fixture-instance"
    cloud.instance_kind = "personal"
    cloud.instance_secret = "synthetic-secret"
    config.save()
    assert _transition_instance_binding(instance_id=cloud.instance_id, instance_kind=cloud.instance_kind)["ready"]
    with closing(connect(path)) as conn:
        assert importer.completed_sqlite_imports(conn)
        payload, = conn.execute("SELECT metadata_json FROM run_definitions WHERE id='legacy'").fetchone()
        assert json.loads(payload)["resource_user_context"]["vibe_instance_kind"] == "personal"


@pytest.mark.parametrize("reason", ["pending-paired", "paired-absent", "legacy-snapshot", "other-receipt", "invalid-config", "unreadable-snapshot"])
@pytest.mark.usefixtures('historical_parent_graph')
def test_unpaired_exception_never_waives_guard_for_unproven_state(stable_unpaired_home, monkeypatch, reason):
    from config import paths
    from config.v2_config import V2Config
    from storage import migration_space, resource_access_service as resources

    path = stable_unpaired_home
    if reason in {"pending-paired", "paired-absent"}:
        config = V2Config.default()
        config.remote_access.vibe_cloud.instance_id = "fixture-instance"
        config.save()
    if reason == "legacy-snapshot":
        _legacy_definition(path)
    elif reason == "invalid-config":
        paths.get_config_path().write_text("{broken")
    with closing(sqlite3.connect(path)) as conn, conn:
        if reason == "pending-paired":
            conn.execute("INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,'now')", (
                resources.LEGACY_DEFERRED_CONTEXT_MIGRATION_KEY,
                '{"schema_version":2,"state":"pending","instance_id":"fixture-instance"}',
            ))
        elif reason == "other-receipt":
            conn.execute("DELETE FROM state_meta WHERE key=?", (importer.PROVISION_EXPIRY_MARKER,))
        elif reason == "unreadable-snapshot":
            conn.execute("DROP INDEX ix_message_deliveries_recovery_owner")
    before = _snapshot(path)
    config_files = set(paths.get_config_dir().rglob("*"))
    with monkeypatch.context() as scoped:
        scoped.setattr(migration_space.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
        with pytest.raises(migration_space.InsufficientMigrationSpaceError):
            migrations.run_migrations(path)
    assert _snapshot(path) == before
    assert set(paths.get_config_dir().rglob("*")) == config_files
    if reason == "unreadable-snapshot":
        # Capacity was checked and the copy taken; the missing required
        # index is also rejected independently at the new head's DDL commit.
        with pytest.raises(RuntimeError, match="missing required index ix_message_deliveries_recovery_owner"):
            migrations.run_migrations(path)
    else:
        assert not migrations.run_migrations(path).skip_snapshot
    copy, = (path.parent / "backups").glob("*/vibe.sqlite")
    assert _snapshot(copy)["database.sql"] == before["database.sql"]
