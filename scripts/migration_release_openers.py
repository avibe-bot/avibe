"""Release evidence for non-service opens. Run only inside an isolated probe home."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3
from unittest.mock import patch


def seed_released_binding(db: Path) -> bool:
    """Install the released binding row. Independently measure the application schema gap."""
    from config.v2_config import V2Config
    from storage import models
    from storage.device_cutover import MAIN_TABLES
    from storage.remote_access_authorization_service import INSTANCE_BINDING_STATE_META_KEY

    config = V2Config.default()
    cloud = config.remote_access.vibe_cloud
    cloud.enabled, cloud.instance_id, cloud.instance_kind, cloud.instance_secret = True, 'fixture', 'organization', 'fixture'
    config.save()
    # Seed a valid released binding, before the head build opens this home.
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("INSERT INTO state_meta(key,value_json,updated_at) VALUES(?,?,CURRENT_TIMESTAMP)",
                     (INSTANCE_BINDING_STATE_META_KEY,
                      '{"schema_version":1,"state":"ready","instance_id":"fixture","instance_kind":"organization","generation":1}'))
        conn.commit()
        return any(
            set(table.columns.keys()) - {row[1] for row in conn.execute(f'PRAGMA table_info("{table.name}")')}
            for table in models.metadata.tables.values() if table.name not in MAIN_TABLES
        )


def check_openers(home: Path) -> None:
    from alembic import command
    from config import paths
    from core.caller_context import CallerContext
    from scripts import migration_release_guard as guard
    from scripts.sqlite_predecessor_contract import _prepare_fixture_registry
    from storage import migrations
    from storage.device_migration_target import device_boundary
    from storage.importer import ensure_sqlite_state
    from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY, metadata_with_resource_user_context
    from vibe.authorization import AuthorizationContext
    from vibe.cli import _cli_invocation_authority

    assert paths.get_sqlite_state_path().resolve() == home.resolve() / 'state/vibe.sqlite'
    graph = migrations._script_directory(migrations.alembic_config())
    cut = device_boundary(graph)
    head = graph.get_current_head()
    if cut is None or cut.revision == head:
        return

    db = paths.get_sqlite_state_path()
    assert not db.exists()
    ensure_sqlite_state(primary_platform='avibe')
    if guard.stamped_revision(db) != head:
        raise guard.MigrationGuardError('Fresh non-service open did not reach head')

    with patch.dict(os.environ, AVIBE_HOME=str(home / 'released-home')):
        db = paths.get_sqlite_state_path()
        db.parent.mkdir(parents=True)
        versions = guard.extract_released_versions('v3.2.11', home / 'released-graph')
        command.upgrade(guard._alembic_config(db, versions), 'head')
        if guard.stamped_revision(db) != cut.down_revision:
            raise guard.MigrationGuardError('Released opener fixture is not the cut parent')
        needs_schema = seed_released_binding(db)
        context = AuthorizationContext(is_remote=True, instance_role='member', instance_access_source='email',
                                       instance_id='fixture', instance_kind='organization', subject='fixture',
                                       organization_id='org', organization_member_id='member', organization_role='member')
        snapshot = metadata_with_resource_user_context({}, context)[RESOURCE_USER_CONTEXT_METADATA_KEY]
        caller = CallerContext(session_id='fixture', is_remote=True, resource_user_context=snapshot)
        admitted = _cli_invocation_authority(caller.to_env())
        if not admitted or not admitted.is_remote or admitted.instance_role != 'member':
            raise guard.MigrationGuardError('Released binding was not admitted as the represented caller')
        try:
            ensure_sqlite_state(primary_platform='avibe')
        except migrations.ServiceUpdatePending as exc:
            if not needs_schema or exc.code != 'service_update_pending':
                raise
        else:
            if needs_schema:
                raise guard.MigrationGuardError('Non-service open admitted an incomplete application schema')
        if guard.stamped_revision(db) != cut.down_revision:
            raise guard.MigrationGuardError('Non-service open changed the released cut parent')
        _prepare_fixture_registry(db.parent.parent, db)
        if guard.stamped_revision(db) != head:
            raise guard.MigrationGuardError('Service preparation did not reach head from the released parent')
