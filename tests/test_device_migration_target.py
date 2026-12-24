"""The production graph must be safe in a plain migration caller, with no service issuer."""
from contextlib import closing
import sqlite3

import pytest
from alembic.script import ScriptDirectory

from storage import migrations
from storage.device_migration_target import device_boundary


@pytest.mark.parametrize('registry_shape', ['table'], indirect=True)
def test_original_cut_context_restores_installed_revision_and_epoch(tmp_path, monkeypatch, registry_shape):
    from storage import importer
    from tests.fixtures.registry_positions import parent_writer_context

    graph = ScriptDirectory.from_config(migrations.alembic_config())
    head = graph.get_current_head()
    expected = (head, migrations.declared_compatibility_epoch(graph, {head}))
    with parent_writer_context(monkeypatch, tmp_path, through_cut=True):
        assert head != '20261201_0107'
        assert (importer._installed_schema_revision(), importer._installed_schema_epoch()) == ('20261201_0107', 4)
    # A same-epoch successor must still recompute the cached epoch on the restored graph.
    assert importer._installed_schema_epoch.cache_info().currsize == 0
    assert (importer._installed_schema_revision(), importer._installed_schema_epoch()) == expected


@pytest.mark.parametrize('registry_shape', ['installed', 'table'], indirect=True)
@pytest.mark.parametrize('existing', [False, True], ids=['fresh', 'existing-parent'])
@pytest.mark.parametrize('requested', ['head', 'explicit-cut'])
def test_bare_candidate_opens_only_fresh_at_head(tmp_path, requested, existing, registry_shape):
    _check_bare_candidate(tmp_path, requested, existing, registry_shape)


@pytest.mark.parametrize('registry_shape', ['table'], indirect=True)
def test_bare_parent_check_detects_missing_table_checker_regression(tmp_path, monkeypatch, registry_shape):
    monkeypatch.setattr(migrations, '_compatible_schema_problem', lambda *a, **kw: None)
    with pytest.raises(pytest.fail.Exception, match=r'DID NOT RAISE.*ServiceUpdatePending'):
        _check_bare_candidate(tmp_path, 'head', True, registry_shape)


def _check_bare_candidate(tmp_path, requested, existing, registry_shape):
    db = tmp_path / 'state' / 'vibe.sqlite'
    graph = ScriptDirectory.from_config(migrations.alembic_config(db))
    cut = device_boundary(graph)
    assert cut is not None and isinstance(cut.down_revision, str)
    if existing:
        migrations.run_migrations(db, revision=cut.down_revision)
    from contextlib import nullcontext
    from tests.fixtures.registry_positions import ordinary_parent_open
    target = cut.revision if requested == 'explicit-cut' else requested
    with ordinary_parent_open(db, shape=registry_shape, unchanged=(db,), first_open=True) if existing else nullcontext():
        migrations.run_migrations(db, revision=target)
    with closing(sqlite3.connect(db)) as conn:
        stamp = cut.down_revision if existing else cut.revision if requested == 'explicit-cut' else graph.get_current_head()
        assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(stamp,)]
        epoch = migrations.declared_compatibility_epoch(graph, {stamp})
        assert conn.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchall() == [(str(epoch),)]
        receipt = conn.execute("SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()
        if existing:
            assert receipt is None
        else:
            import json
            assert json.loads(receipt[0])['phase'] == 'uninspected'
        assert bool(conn.execute("SELECT 1 FROM sqlite_schema WHERE name GLOB 'device_sealed_*'").fetchone()) is not existing
        before = list(conn.iterdump())
    with ordinary_parent_open(db, shape=registry_shape, unchanged=(db,)) if existing else nullcontext():
        decision = migrations.run_migrations(db, revision=target)
        assert decision.backup_revisions is None
    assert not (db.parent / 'mobile').exists()
    assert not (db.parent / 'backups').exists()
    with closing(sqlite3.connect(db)) as conn:
        assert list(conn.iterdump()) == before


def test_cli_stamp_inspection_opens_existing_registry_read_only(tmp_path, monkeypatch):
    from config import paths
    from vibe import cli

    path = tmp_path / 'stamp #1%.sqlite'
    monkeypatch.setattr(paths, 'get_sqlite_state_path', lambda: path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE alembic_version(version_num TEXT)')
        db.execute("INSERT INTO alembic_version VALUES ('example')")
    real_connect = sqlite3.connect
    def checked(*args, **kwargs):
        db = real_connect(*args, **kwargs)
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            db.execute('CREATE TABLE forbidden(x)')
        return db
    monkeypatch.setattr(cli.sqlite3, 'connect', checked)
    assert cli._current_sqlite_revision() == 'example'
    path.unlink()
    assert cli._current_sqlite_revision() is None and not path.exists()


@pytest.mark.parametrize('empty', [True, False])
def test_invalid_parent_upgrade_rolls_back_before_parent_stamp(tmp_path, original_cut_graph, empty):
    db = tmp_path / 'vibe.sqlite'
    graph = ScriptDirectory.from_config(migrations.alembic_config(db))
    parent = graph.get_revision(device_boundary(graph).down_revision)
    previous = parent.down_revision
    migrations.run_migrations(db, revision=previous)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('DROP INDEX ix_messages_turn_id')
        if not empty:
            conn.execute("INSERT INTO state_meta VALUES ('personal-setting', 'true', 'today')")
    if empty:
        migrations.run_migrations(db)
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute("SELECT 1 FROM sqlite_schema WHERE name='ix_messages_turn_id'").fetchone()
        db, = tmp_path.glob('vibe.sqlite.unfinished-*')
    else:
        with pytest.raises(RuntimeError, match='missing required index ix_messages_turn_id'):
            migrations.run_migrations(db)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(previous,)]


def test_unguarded_successor_request_stops_at_declared_parent(tmp_path, original_cut_graph):
    db = tmp_path / 'vibe.sqlite'
    graph_dir = original_cut_graph
    graph = ScriptDirectory.from_config(migrations.alembic_config(db))
    cut = device_boundary(graph)
    assert cut is not None
    successor = '20991231_9999'
    (graph_dir / 'versions' / '20991231_9999_sentinel.py').write_text(
        f'revision = {successor!r}\ndown_revision = {cut.revision!r}\n'
        "MIGRATION_COMPATIBILITY = 'additive'\n"
        "def upgrade():\n    raise AssertionError('successor entered without a verified pair')\n",
        encoding='utf-8',
    )
    migrations.run_migrations(db, revision=cut.down_revision)
    for requested in (successor, 'head'):
        decision = migrations.run_migrations(db, revision=requested)
        assert decision.effective_revision == cut.down_revision
        assert decision.backup_revisions is None
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(cut.down_revision,)]
    assert not (db.parent / 'backups').exists()


@pytest.mark.parametrize('ships,missing_main', [(False, False), (True, False), (False, True), (True, True)])
def test_first_transaction_crash_leaves_a_recoverable_registry(tmp_path, monkeypatch, ships, missing_main, released_device_data):
    import os
    import subprocess
    import sys
    from core import device_channel_release

    # Differential file-open contract only; not device activation evidence.
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', ships)

    db = tmp_path / 'vibe.sqlite'
    released_device_data(db)
    child = subprocess.run([sys.executable, '-c', (
        'import os, sqlite3, sys\n'
        'db = sqlite3.connect(sys.argv[1])\n'
        'db.execute("PRAGMA journal_mode=DELETE")\n'
        'db.execute("BEGIN IMMEDIATE")\n'
        'db.execute("CREATE TABLE not_committed(x)")\n'
        'os._exit(42)\n'
    ), str(db)])
    assert child.returncode == 42
    journal = db.with_name('vibe.sqlite-journal')
    original = db.stat()
    assert original.st_size == 0 and journal.is_file()
    if missing_main:
        db.rename(tmp_path / 'retained-original')
        if ships:
            before = journal.read_bytes()
            with pytest.raises(migrations.IncompatibleDatabaseRevisionError, match='recovery files present'):
                migrations.run_migrations(db)
            assert not os.path.lexists(db) and journal.read_bytes() == before
            return
    migrations.run_migrations(db)
    assert os.path.samestat(original, db.stat()) == (not missing_main)
    graph = ScriptDirectory.from_config(migrations.alembic_config(db))
    with closing(sqlite3.connect(db)) as conn:
        expected = graph.get_current_head() if ships else device_boundary(graph).down_revision
        assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(expected,)]
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='not_committed'").fetchone()
    assert not db.with_name('vibe.sqlite-journal').exists()


@pytest.mark.parametrize('empty_main,suffix', [(False, '-journal'), (False, '-wal'), (False, '-shm'),
                                                (True, '-wal'), (True, '-shm')])
def test_unattributable_registry_sidecar_is_preserved(tmp_path, monkeypatch, empty_main, suffix):
    from core import device_channel_release

    # Exercise only the file-open rule here, never claim switch evidence.
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    db = tmp_path / 'vibe.sqlite'
    if empty_main:
        db.touch()
    sidecar = db.with_name(db.name + suffix)
    sidecar.write_bytes(b'orphan recovery evidence')
    with pytest.raises(migrations.IncompatibleDatabaseRevisionError, match='recovery files present') as caught:
        migrations.run_migrations(db)
    assert sidecar.name in str(caught.value)
    assert sidecar.read_bytes() == b'orphan recovery evidence'
    assert db.exists() == empty_main
    if empty_main:
        assert db.stat().st_size == 0


@pytest.mark.parametrize('replacement', [False, True], ids=['removed', 'replaced'])
def test_factory_remembers_identity_from_before_preflight(tmp_path, monkeypatch, replacement):
    from core import device_channel_release
    from storage.db import create_sqlite_engine

    path = tmp_path / 'vibe.sqlite'
    migrations.run_migrations(path)
    # Disappearance without any sidecar is the distinct late-selection case.
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('PRAGMA journal_mode=DELETE').fetchone() == ('delete',)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    preflight = migrations.preflight_for_write
    def change_after_preflight(selected, **kwargs):
        decision = preflight(selected, **kwargs)
        path.rename(path.with_suffix('.retained'))
        if replacement:
            path.write_bytes(b'not the registry selected before preflight')
        return decision
    monkeypatch.setattr(migrations, 'preflight_for_write', change_after_preflight)
    engine = create_sqlite_engine(path)
    try:
        with pytest.raises(migrations.IncompatibleDatabaseRevisionError, match='changed since selection'), engine.connect():
            pytest.fail('a factory admitted a different registry than it preflighted')
        if replacement:
            assert path.read_bytes() == b'not the registry selected before preflight'
        else:
            assert not path.exists()
    finally:
        engine.dispose()


@pytest.mark.parametrize('reconnect', [False, True])
def test_physical_writer_refuses_orphan_before_sqlite_open(tmp_path, monkeypatch, reconnect):
    import subprocess
    import sys
    from core import device_channel_release
    from storage.db import create_sqlite_engine

    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    path = tmp_path / 'vibe.sqlite'
    engine = create_sqlite_engine(path)
    try:
        if reconnect:
            with engine.connect() as conn:
                conn.exec_driver_sql('SELECT 1')
            engine.dispose()
            path.rename(path.with_suffix('.original'))
        child = subprocess.run([sys.executable, '-c', (
            'import sqlite3, os, sys\n'
            'db = sqlite3.connect(sys.argv[1])\n'
            'db.execute("PRAGMA journal_mode=DELETE")\n'
            'db.execute("BEGIN IMMEDIATE")\n'
            'db.execute("CREATE TABLE interrupted(x)")\n'
            'os._exit(42)\n'
        ), str(path)])
        assert child.returncode == 42 and path.stat().st_size == 0
        path.rename(path.with_suffix('.interrupted'))
        journal = path.with_name(path.name + '-journal')
        before = journal.read_bytes()
        assert before
        with pytest.raises(migrations.IncompatibleDatabaseRevisionError, match='recovery files present'), engine.connect():
            pytest.fail('physical open of orphan journal succeeded')
        assert not path.exists() and journal.read_bytes() == before
    finally:
        engine.dispose()


@pytest.mark.parametrize('entry', ['preflight', 'reset', 'repair', 'stamp'])
def test_raw_migration_open_keeps_config_selection(tmp_path, monkeypatch, entry):
    from core import device_channel_release

    path = tmp_path / 'registry.sqlite'
    other = tmp_path / 'unrelated.sqlite'
    for candidate in (path, other):
        with closing(sqlite3.connect(candidate)) as conn:
            conn.execute('CREATE TABLE keep(x)')
    alias = tmp_path / 'selected.sqlite'
    alias.symlink_to(path)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    cfg = migrations.alembic_config(alias)
    before = [candidate.read_bytes() for candidate in (path, other)]
    alias.unlink()
    alias.symlink_to(other)
    operations = {
        'preflight': migrations.preflight_database,
        'reset': migrations._reset_unreleased_initial_schema_drift,
        'repair': migrations._repair_unreleased_head_schema_drift,
        'stamp': migrations._stamp_existing_initial_schema,
    }
    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **kw: pytest.fail('opened SQLite after redirection'))
    with pytest.raises(migrations.IncompatibleDatabaseRevisionError, match='changed since selection'):
        operations[entry](path, cfg=cfg)
    assert [candidate.read_bytes() for candidate in (path, other)] == before


@pytest.mark.parametrize('entry', ['preflight', 'reset', 'repair', 'stamp'])
def test_migration_reopen_does_not_create_a_vanished_registry(tmp_path, monkeypatch, entry):
    from core import device_channel_release

    path = tmp_path / 'established.sqlite'
    with closing(sqlite3.connect(path)) as db:
        db.execute('CREATE TABLE retained(x)')
    retained = tmp_path / 'retained.sqlite'
    cfg = migrations.alembic_config(path)
    # Exercise the physical re-open only, not the release cut. Remove the
    # already-observed file at the DBAPI boundary, after all existence checks.
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    original = sqlite3.connect
    opened = []
    def disappear(database, *args, **kwargs):
        opened.append(database)
        path.rename(retained)
        return original(database, *args, **kwargs)
    monkeypatch.setattr(sqlite3, 'connect', disappear)
    operations = {
        'preflight': lambda: migrations.preflight_database(path, cfg=cfg),
        'reset': lambda: migrations._reset_unreleased_initial_schema_drift(path),
        'repair': lambda: migrations._repair_unreleased_head_schema_drift(path),
        'stamp': lambda: migrations._stamp_existing_initial_schema(path, cfg),
    }
    with pytest.raises(sqlite3.OperationalError):
        operations[entry]()
    assert len(opened) == 1 and retained.is_file() and not path.exists()


@pytest.mark.parametrize('query', ['?timeout=1', '?uri=true&mode=rwc'])
def test_unsupported_bare_alembic_disk_url_refuses_before_connect(tmp_path, monkeypatch, query):
    from alembic import command
    from alembic.config import Config
    from core import device_channel_release

    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    path = tmp_path / 'bare.sqlite'
    journal = tmp_path / 'bare.sqlite-journal'
    journal.write_bytes(b'preserve')
    cfg = Config()
    migrations.set_literal_main_option(cfg, 'script_location', str(migrations.alembic_dir()))
    migrations.set_literal_main_option(cfg, 'sqlalchemy.url', f'sqlite:///{path}{query}')
    monkeypatch.setattr(sqlite3.dbapi2, 'connect', lambda *_a, **_kw: pytest.fail('physical SQLite open'))
    with pytest.raises(migrations.IncompatibleDatabaseRevisionError, match='Unsupported Alembic registry URL'):
        command.upgrade(cfg, migrations.INITIAL_REVISION)
    assert not path.exists() and journal.read_bytes() == b'preserve'


@pytest.mark.parametrize('change', ['removed', 'orphan', 'redirected'])
def test_alembic_config_does_not_recreate_or_redirect_registry(tmp_path, monkeypatch, change):
    from alembic import command
    from core import device_channel_release

    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)  # physical file admission only
    path = tmp_path / 'registry.sqlite'
    path.touch()
    alias = tmp_path / 'alias.sqlite'
    alias.symlink_to(path)
    cfg = migrations.alembic_config(alias if change == 'redirected' else path)
    retained = tmp_path / 'retained.sqlite'
    if change == 'redirected':
        retained.touch()
        alias.unlink()
        alias.symlink_to(retained)
    else:
        path.rename(retained)
    journal = path.with_name(path.name + '-journal')
    if change == 'orphan':
        journal.write_bytes(b'preserve the recovery file')
    with pytest.raises(migrations.IncompatibleDatabaseRevisionError):
        command.upgrade(cfg, migrations.INITIAL_REVISION)
    assert path.exists() == (change == 'redirected') and retained.read_bytes() == b''
    if change == 'redirected':
        assert path.read_bytes() == b''
    if change == 'orphan':
        assert journal.read_bytes() == b'preserve the recovery file'


def test_session_lookup_on_historical_precut_db_preserves_metadata_bootstrap(tmp_path):
    from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService

    db = tmp_path / 'vibe.sqlite'
    migrations.run_migrations(db, revision=migrations.INITIAL_REVISION)
    with closing(sqlite3.connect(db)) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='run_definitions'").fetchone()
    with closing(SQLiteSessionsService(db)) as sessions:
        assert sessions.classify_reserved_agent_session('absent') == RESERVATION_ABSENT
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_schema WHERE name='run_definitions'").fetchone()
        assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(migrations.INITIAL_REVISION,)]


def test_owner_proof_reservation_refuses_orphan_before_dbapi(tmp_path, monkeypatch):
    from config import paths
    from core import device_channel_release
    from core.mobile_health_contract import ChannelRegistryUnavailable
    from storage import mobile_read_proof

    db = tmp_path / 'registry.sqlite'
    journal = tmp_path / 'registry.sqlite-journal'
    journal.write_bytes(b'keep recovery evidence')
    monkeypatch.setattr(paths, 'get_sqlite_state_path', lambda: db)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(sqlite3, 'connect', lambda *_a, **_kw: pytest.fail('opened an unbound proof writer'))
    with pytest.raises(ChannelRegistryUnavailable), mobile_read_proof._registry(timeout=0):
        pytest.fail('granted a reservation without a registry')
    assert not db.exists() and journal.read_bytes() == b'keep recovery evidence'


@pytest.mark.parametrize('entry', ['lookup', 'reconnect', 'optional-writer'])
def test_cached_writers_keep_selected_alias(tmp_path, monkeypatch, entry, released_device_data):
    from config import paths
    from core import device_channel_release
    from storage import db as factory

    registry = tmp_path / 'registry.sqlite'
    released_device_data(registry)
    migrations.run_migrations(registry)
    alias = tmp_path / 'selected.sqlite'
    alias.symlink_to(registry)
    foreign = tmp_path / 'other.sqlite'
    foreign.write_bytes(b'not the selected database')
    monkeypatch.setattr(paths, 'get_sqlite_state_path', lambda: alias)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    engine = factory.get_cached_sqlite_engine()
    try:
        with engine.connect() as conn:
            assert conn.exec_driver_sql('SELECT 1').scalar_one() == 1
        with factory.try_admitted_sqlite_writer() as conn:
            assert conn.exec_driver_sql('PRAGMA busy_timeout').scalar_one() == 0
        engine.dispose()

        def redirect():
            alias.unlink()
            alias.symlink_to(foreign)

        if entry == 'optional-writer':
            # Change the spelling after the cache check, before physical open.
            create = factory.create_engine
            def redirect_after_check(*args, **kwargs):
                redirect()
                return create(*args, **kwargs)
            monkeypatch.setattr(factory, 'create_engine', redirect_after_check)
        else:
            redirect()
        with pytest.raises(migrations.IncompatibleDatabaseRevisionError, match='changed since selection'):
            if entry == 'lookup':
                factory.get_cached_sqlite_engine()
            elif entry == 'reconnect':
                with engine.connect():
                    pytest.fail('reopened after alias changed')
            else:
                with factory.try_admitted_sqlite_writer():
                    pytest.fail('optional writer opened after alias changed')
        assert foreign.read_bytes() == b'not the selected database'
    finally:
        factory.dispose_cached_sqlite_engines(registry)
    alias.unlink()
    alias.symlink_to(registry)
    try:
        with pytest.raises(RuntimeError, match='not yet admitted'), factory.try_admitted_sqlite_writer():
            pytest.fail('offline disposal left an alias admitted')
    finally:
        factory.dispose_cached_sqlite_engines(alias)


@pytest.mark.parametrize(
    ('first_full', 'second_full'),
    [(False, True), (True, False)],
    ids=['normal_then_full', 'full_then_normal'],
)
def test_cached_writers_share_binding_across_durability_tiers(
    tmp_path, monkeypatch, first_full, second_full, released_device_data,
):
    from config import paths
    from core import device_channel_release
    from storage import db as factory

    home_a = tmp_path / 'home_a'
    home_b = tmp_path / 'home_b'
    home_a.mkdir()
    home_b.mkdir()
    registry = home_a / 'registry.sqlite'
    released_device_data(registry)
    migrations.run_migrations(registry)
    foreign = home_b / 'foreign.sqlite'
    released_device_data(foreign)
    migrations.run_migrations(foreign)

    alias = tmp_path / 'selected.sqlite'
    alias.symlink_to(registry)
    monkeypatch.setattr(paths, 'get_sqlite_state_path', lambda: alias)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    factory.dispose_cached_sqlite_engines()
    try:
        # Opening both durability tiers on the same alias reuses one RegistryBinding while isolating pools.
        first_engine = factory.get_cached_sqlite_engine(synchronous_full=first_full)
        second_engine = factory.get_cached_sqlite_engine(synchronous_full=second_full)
        assert first_engine is not second_engine
        key_first = (alias.expanduser().absolute(), False, True, False, first_full)
        key_second = (alias.expanduser().absolute(), False, True, False, second_full)
        assert factory._cached_bindings[key_first] is factory._cached_bindings[key_second]
    finally:
        factory.dispose_cached_sqlite_engines(registry)
    assert factory._cached_engines == {}
    assert factory._cached_bindings == {}

    # Swapping the alias to another valid database before opening the other tier must raise.
    try:
        first_engine = factory.get_cached_sqlite_engine(synchronous_full=first_full)
        with first_engine.connect() as conn:
            assert conn.exec_driver_sql('PRAGMA synchronous').scalar_one() == (2 if first_full else 1)

        alias.unlink()
        alias.symlink_to(foreign)

        with pytest.raises(migrations.IncompatibleDatabaseRevisionError, match='changed since selection'):
            factory.get_cached_sqlite_engine(synchronous_full=second_full)
        key_second = (alias.expanduser().absolute(), False, True, False, second_full)
        assert key_second not in factory._cached_engines
        assert key_second not in factory._cached_bindings
    finally:
        factory.dispose_cached_sqlite_engines(registry)
        factory.dispose_cached_sqlite_engines(alias)


@pytest.mark.parametrize('read_only', [False, True])
def test_new_connection_on_cached_engine_rechecks_in_place_partial_evidence(tmp_path, monkeypatch, read_only, original_cut_graph):
    from sqlalchemy import event

    from config import paths
    from core.mobile_health_contract import MobileError
    from storage import device_cutover as cut
    from storage.db import dispose_cached_sqlite_engines, get_cached_sqlite_engine
    from storage.device_legacy_provider import serving_layout, serving_resolver
    from storage.device_migration_target import check_connection_cut

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'home'))
    db = paths.get_sqlite_state_path()
    migrations.run_migrations(db, revision=device_boundary(ScriptDirectory.from_config(migrations.alembic_config(db))).down_revision)
    engine = get_cached_sqlite_engine(db, read_only=read_only)
    physical_opens = 0

    @event.listens_for(engine, 'connect')
    def _count_physical_open(_dbapi_conn, _record):
        nonlocal physical_opens
        physical_opens += 1

    try:
        with engine.connect() as conn:
            assert conn.exec_driver_sql('SELECT 1').scalar_one() == 1
            assert physical_opens == 1
            conn.exec_driver_sql('BEGIN')
            assert check_connection_cut(conn.connection.driver_connection, db) is False
            assert serving_layout(conn) == 'predecessor'
            assert cut.verified_predecessor(conn) is True
        engine.dispose()  # Same factory memo and Engine; next checkout must physically reopen.
        identity = db.stat().st_ino
        with closing(sqlite3.connect(db)) as writer:
            assert writer.execute('PRAGMA journal_mode=DELETE').fetchone() == ('delete',)
            writer.execute('ALTER TABLE system_schedule_attempts RENAME TO device_sealed_system_schedule_attempts')
        assert db.stat().st_ino == identity
        assert get_cached_sqlite_engine(db, read_only=read_only) is engine
        with engine.connect() as conn:
            assert conn.exec_driver_sql('SELECT 1').scalar_one() == 1
            assert physical_opens == 2
            assert db.stat().st_ino == identity
            if read_only:
                assert conn.exec_driver_sql('PRAGMA query_only').scalar_one() == 1
            conn.exec_driver_sql('BEGIN')
            assert check_connection_cut(conn.connection.driver_connection, db) is True
            assert serving_layout(conn) == 'unavailable'
            with pytest.raises(cut.CutoverNotReady):
                cut.verified_predecessor(conn)
            with pytest.raises(cut.CutoverNotReady):
                cut.require_completed_main(conn, path=db)
            with pytest.raises(cut.CutoverNotReady):
                cut.open_paired_source(conn)
            with pytest.raises(MobileError, match='device_channel_not_ready') as exc_info:
                serving_resolver()(conn)
            assert exc_info.value.status == 503
        with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as check:
            expected_journal = 'delete' if read_only else 'wal'
            assert check.execute('PRAGMA journal_mode').fetchone() == (expected_journal,)
            tables = {row[0] for row in check.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            assert 'device_sealed_system_schedule_attempts' in tables
            assert 'system_schedule_attempts' not in tables
            assert 'system_schedule_operations' in tables
            assert not check.execute('SELECT 1 FROM state_meta WHERE key=?', (cut.PHASE_KEY,)).fetchone()
        if read_only:
            assert not db.with_name(db.name + '-wal').exists()
            assert not db.with_name(db.name + '-shm').exists()
    finally:
        dispose_cached_sqlite_engines(db)


def test_partial_evidence_never_treated_as_an_uncut_parent(tmp_path, monkeypatch, original_cut_graph):
    from config import paths
    from core.mobile_health_contract import MobileError
    from storage import device_cutover as cut
    from storage.device_legacy_provider import serving_layout, serving_resolver
    from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'home'))
    db = paths.get_sqlite_state_path()
    graph = ScriptDirectory.from_config(migrations.alembic_config(db))
    boundary = device_boundary(graph)
    assert boundary is not None and isinstance(boundary.down_revision, str)
    migrations.run_migrations(db, revision=boundary.down_revision)
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('BEGIN')
        assert cut.verified_predecessor(conn) is True
        assert serving_layout(conn) == 'predecessor'

    with closing(sqlite3.connect(db)) as conn:
        conn.execute('ALTER TABLE system_schedule_attempts RENAME TO device_sealed_system_schedule_attempts')

    for decision in (
        migrations.run_migrations(db),
        migrations.run_migrations(db, revision=boundary.revision),
        migrations.run_migrations(db, move_empty=True),
    ):
        assert decision.effective_revision == boundary.down_revision
        assert decision.backup_revisions is None
        assert decision.move_after_parent is False
    assert not (db.parent / 'backups').exists()
    assert not (db.parent / 'mobile').exists()

    with closing(SQLiteSessionsService(db)) as sessions:
        assert sessions.classify_reserved_agent_session('absent') == RESERVATION_ABSENT

    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(boundary.down_revision,)]
        assert conn.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchall() == [('3',)]
        assert not conn.execute('SELECT 1 FROM state_meta WHERE key=?', (cut.PHASE_KEY,)).fetchone()
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        assert 'device_sealed_system_schedule_attempts' in tables
        assert 'system_schedule_attempts' not in tables
        assert 'system_schedule_operations' in tables
        conn.execute('BEGIN')
        assert serving_layout(conn) == 'unavailable'
        with pytest.raises(cut.CutoverNotReady):
            cut.verified_predecessor(conn)
        with pytest.raises(cut.CutoverNotReady):
            cut.require_completed_main(conn, path=db)
        with pytest.raises(cut.CutoverNotReady):
            cut.open_paired_source(conn)
        with pytest.raises(MobileError, match='device_channel_not_ready') as exc_info:
            serving_resolver()(conn)
        assert exc_info.value.status == 503
