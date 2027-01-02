from __future__ import annotations

import logging
from logging.config import fileConfig
import sqlite3
import threading
from weakref import WeakKeyDictionary

from alembic import context
from sqlalchemy import engine_from_config, event, pool
from sqlalchemy.schema import CreateIndex

from storage.compatibility import BRIDGE_REVISION
from storage.db import _SHARED_SQLITE_COMPILED_CACHE
from storage.models import metadata

_SCRIPT_REVISION_SETS_LOCK = threading.Lock()
_SCRIPT_REVISION_SETS: WeakKeyDictionary[object, tuple[frozenset[str], frozenset[str], frozenset[str]]] = (
    WeakKeyDictionary()
)


def _script_revision_sets(script) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    with _SCRIPT_REVISION_SETS_LOCK:
        cached = _SCRIPT_REVISION_SETS.get(script)
        if cached is not None:
            return cached
    script_heads = frozenset(script.get_heads())
    installed = frozenset(item.revision for item in script.walk_revisions())
    modern = (
        frozenset(item.revision for item in script.walk_revisions(base=BRIDGE_REVISION))
        if BRIDGE_REVISION in installed else frozenset()
    )
    result = (script_heads, installed, modern)
    with _SCRIPT_REVISION_SETS_LOCK:
        _SCRIPT_REVISION_SETS[script] = result
    return result

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = metadata


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    from core import device_channel_release

    guard = binding = None
    if device_channel_release.SHIPS_V1:
        from pathlib import Path
        from sqlalchemy.engine import make_url
        from storage.db import RegistryBinding, bind_registry_engine
        from storage.migrations import IncompatibleDatabaseRevisionError
        from vibe.device_cutover_handoff import alembic_guard

        raw = config.get_main_option('sqlalchemy.url')
        # Preserve the issuer's typed refusal of a redirected guarded run.
        # This checks authority; it does not open the SQLite target.
        guard = alembic_guard(raw)
        selected = config.attributes.get('device_registry_open')
        if selected is not None:
            expected_url, binding = selected
            if raw != expected_url:
                raise IncompatibleDatabaseRevisionError('Registry URL changed after migration configuration')
            binding.check()
        else:
            url = make_url(raw)
            if (url.drivername not in ('sqlite', 'sqlite+pysqlite') or url.query
                    or url.host or url.username or url.password or url.port is not None
                    or (url.database or '').startswith('file:')):
                raise IncompatibleDatabaseRevisionError('Unsupported Alembic registry URL')
            if url.database not in (None, '', ':memory:'):
                binding = RegistryBinding(Path(url.database))
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        execution_options={"compiled_cache": _SHARED_SQLITE_COMPILED_CACHE},
        **({'creator': guard.connect_registry} if guard is not None else {}),
    )
    if binding is not None and guard is None:
        bind_registry_engine(connectable, binding, allow_create=True)
    if guard is not None:
        # The revision returns before Alembic stamps and commits. Revalidate
        # the same driver at the outer commit, not on a later pooled checkout.
        @event.listens_for(connectable, 'commit')
        def check_handoff_at_commit(conn):
            if conn.connection.driver_connection.in_transaction:
                guard.require_registry(conn)
            else:
                guard.require_live()  # e.g. the initial connection PRAGMAs

    # Only migration DDL emits this notice. Keep the revision itself literal
    # so the additive migration classifier can prove the operation as usual.
    @event.listens_for(connectable, "before_execute")
    def log_index_build(conn, clauseelement, multiparams, params, execution_options):
        if isinstance(clauseelement, CreateIndex) and clauseelement.element.name in {
            "ix_agent_runs_timeline_times", "ix_turns_session_started", "ix_who_messages_legacy",
            "ix_who_runs_incoming", "ix_who_runs_outgoing", "ix_delegations_recipient_message",
            "ix_definitions_armed_kind", "ix_agents_archived",
            "ix_agent_events_created_visibility_type", "ix_messages_author_type_created_context",
            "ix_vault_audit_secret_event_ts_id", "ix_agent_runs_definition_type_updated_id",
            "ix_vault_requests_status_expires",
        }:
            logging.getLogger("storage.migrations").info("Building SQLite index %s", clauseelement.element.name)

    with connectable.connect() as connection:
        connection.exec_driver_sql("PRAGMA journal_mode = WAL")
        connection.exec_driver_sql("PRAGMA synchronous = FULL")
        connection.exec_driver_sql("PRAGMA foreign_keys = ON")
        connection.exec_driver_sql("PRAGMA busy_timeout = 5000")
        connection.commit()

        context.configure(connection=connection, target_metadata=target_metadata)
        migration_fn = context.get_context().opts["fn"]
        from storage.migrations import _script_directory

        script = (
            context.script
            if config.get_main_option("version_locations") and getattr(context, "script", None) is not None
            else _script_directory(config)
        )
        script_heads, _installed, modern = _script_revision_sets(script)
        fk_cache_snapshot: tuple[tuple[str, str], ...] | None = None
        fk_cache_referenced: frozenset[str] = frozenset()
        run_file_epochs: dict[str, int] = {}
        installed_boundary_cache: list[tuple[bool, object]] = []

        def transactional_steps(heads, migration_context):
            nonlocal fk_cache_snapshot, fk_cache_referenced
            # SQLite's legacy driver does not BEGIN for DDL. Start the real
            # transaction before Alembic enters each new migration, then let
            # Alembic commit its work and version stamp together. Released
            # pre-bridge revisions retain their original transaction behavior.
            for step in migration_fn(heads, migration_context):
                revision = getattr(step, 'revision', None)
                publish = config.attributes.get('publish_database_step')
                if publish and revision is not None:
                    publish(revision.revision)
                if (config.attributes.get('new_device_registry') and getattr(step, 'is_upgrade', False)
                        and revision is not None and revision.down_revision is None):
                    # The empty alembic_version table may already be durable. First
                    # application DDL, first stamp and the origin marker below must
                    # commit together, or a crash could make orphan Health adoptable.
                    connection.exec_driver_sql('BEGIN IMMEDIATE')
                elif getattr(revision, 'revision', None) in modern:
                    raw = connection.connection.driver_connection
                    if raw.in_transaction:
                        raise RuntimeError("new migration unexpectedly entered with an open SQLite transaction")
                    fk_snapshot = tuple(
                        raw.execute(
                            "SELECT name, sql FROM main.sqlite_master "
                            "WHERE type = 'table' AND instr(upper(coalesce(sql, '')), 'REFERENCES') > 0 "
                            "ORDER BY name"
                        ).fetchall()
                    )
                    if fk_snapshot != fk_cache_snapshot:
                        fk_cache_referenced = frozenset(
                            fk[2].casefold()
                            for (name, _sql) in fk_snapshot
                            for fk in raw.execute('PRAGMA main.foreign_key_list("' + name.replace('"', '""') + '")')
                        )
                        fk_cache_snapshot = fk_snapshot
                    referenced_tables = fk_cache_referenced
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                    original = step.migration_fn

                    def atomic_migration(*args, _original=original, **kwargs):
                        def authorize(action, arg1, arg2, _database, _source):
                            if action in {sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT,
                                          sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH}:
                                return sqlite3.SQLITE_DENY
                            if action == sqlite3.SQLITE_DROP_TABLE and arg1.casefold() in referenced_tables:
                                # Batch rebuild's DROP would cascade into child
                                # data while foreign_keys remains enabled.
                                return sqlite3.SQLITE_DENY
                            if action == sqlite3.SQLITE_PRAGMA and arg2 is not None and arg1.lower() not in {
                                "table_info", "table_xinfo", "index_list", "index_info", "index_xinfo",
                                "foreign_key_list",
                            }:
                                return sqlite3.SQLITE_DENY
                            return sqlite3.SQLITE_OK

                        # Do not let helpers/autocommit/executescript split new
                        # DDL/data from its stamp and epoch. Released rebuilds
                        # are unchanged; a new rebuild must be designed to work
                        # inside this boundary, not opt out as "breaking".
                        raw.set_authorizer(authorize)
                        try:
                            return _original(*args, **kwargs)
                        finally:
                            # None is only supported here from Python 3.11.
                            # An allow-all callback also resets safely on 3.10.
                            raw.set_authorizer(lambda *_: sqlite3.SQLITE_OK)

                    step.migration_fn = atomic_migration
                yield step

        def validate_epoch_schema(*, ctx, step, heads, run_args):
            # Keep the origin with the new main, even if the optional worker is
            # interrupted or a command initializes the registry before the service.
            if (step.is_upgrade and config.attributes.get('new_device_registry')
                    and connection.exec_driver_sql("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='state_meta'").first()):
                connection.exec_driver_sql("INSERT OR IGNORE INTO state_meta(key,value_json,updated_at) "
                                           "VALUES('device.storage.new-registry.v1','true',strftime('%Y-%m-%dT%H:%M:%fZ','now'))")
                config.attributes.pop('new_device_registry')
            if not step.is_upgrade or not heads.intersection(modern):
                return
            from storage.compatibility import read_compatibility_epoch, require_supported_compatibility_epoch
            from storage.migrations import (
                ServiceUpdatePending, _DEFAULT_DECLARED_COMPATIBILITY_EPOCH, _MissingApplicationSchema,
                _compatible_schema_problem, alembic_config, declared_compatibility_epoch,
            )

            raw = connection.connection.driver_connection
            epoch = read_compatibility_epoch(raw)
            # Every modern revision is its own transaction. Validate its epoch
            # before each commit, not only the final head: a later failure/crash
            # must not expose a restrictive intermediate schema under an old epoch.
            expected_epoch = (
                declared_compatibility_epoch(script, heads, _file_epoch_cache=run_file_epochs)
                if declared_compatibility_epoch is _DEFAULT_DECLARED_COMPATIBILITY_EPOCH
                else declared_compatibility_epoch(script, heads)
            )
            if epoch != expected_epoch:
                raise RuntimeError("compatibility_epoch does not match the committed schema revision")
            # The release-graph guard drives historical version_locations with
            # today's env.py. A historical head must not require today's new
            # columns; only the actual installed head owns this schema check.
            if heads == script_heads or config.attributes.get('parent_ceiling'):
                if not installed_boundary_cache:
                    from storage.device_migration_target import device_boundary

                    installed_graph = frozenset(_script_directory(alembic_config()).get_heads()) == script_heads
                    installed_boundary_cache.append((installed_graph, device_boundary(script) if installed_graph else None))
                installed_graph, boundary = installed_boundary_cache[0]
                at_parent_target = (config.attributes.get('parent_ceiling') and boundary is not None
                                    and heads == {boundary.down_revision})
                if installed_graph and (heads == script_heads or at_parent_target):
                    require_supported_compatibility_epoch(epoch)
                    problem = _compatible_schema_problem(raw, script=script)
                    if problem:
                        if at_parent_target and isinstance(problem, _MissingApplicationSchema):
                            raise ServiceUpdatePending()
                        raise RuntimeError(problem)

        context.configure(
            connection=connection, target_metadata=target_metadata, fn=transactional_steps,
            on_version_apply=validate_epoch_schema,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
