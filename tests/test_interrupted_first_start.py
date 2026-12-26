"""An old, interrupted bootstrap is evidence for a diagnosis, never a repair."""
from contextlib import closing
import sqlite3

import pytest
from sqlalchemy import exc as sa_exc

from config import paths
from storage import migrations
from vibe import runtime

pytestmark = pytest.mark.no_sqlite_template


@pytest.fixture(scope='module')
def interrupted_template(tmp_path_factory):
    path = tmp_path_factory.mktemp('interrupted') / 'old.sqlite'
    migrations.run_migrations(path, revision='20260731_0043')
    with closing(sqlite3.connect(path)) as db:
        db.execute('ALTER TABLE agent_sessions ADD COLUMN queue_hold_state TEXT')
        db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    return path


@pytest.fixture
def registry(interrupted_template, sqlite_db_factory):
    return sqlite_db_factory(paths.get_sqlite_state_path(), template=interrupted_template)


def test_interrupted_0044_at_service_start(registry, configured_service_lock, monkeypatch):
    # Keep references so garbage collection cannot hide an unclosed pre-bridge
    # connection. Our own handles must not leave WAL/SHM at diagnosis time.
    handles = []
    open_existing = migrations._open_existing_for_write

    def observe(*args, **kwargs):
        db = open_existing(*args, **kwargs)
        handles.append(db)
        return db

    monkeypatch.setattr(migrations, '_open_existing_for_write', observe)
    with runtime.service_database_preparation(), pytest.raises(migrations.InterruptedFirstStartError) as raised:
        migrations.run_migrations(registry)
    error = raised.value
    assert error.code == 'interrupted_first_start'
    assert error.path == registry.resolve()
    assert isinstance(error.__cause__, sa_exc.OperationalError)
    assert str(error.__cause__.orig) == 'duplicate column name: queue_hold_state'
    assert str(error) == str(error.__cause__)


def test_lost_index_detected_only_at_final_validation(configured_service_lock):
    path = paths.get_sqlite_state_path()
    with runtime.service_database_preparation():
        migrations.run_migrations(path, revision='20260811_0050')
        with closing(sqlite3.connect(path)) as db:
            db.execute('DROP INDEX ix_message_deliveries_turn')
        with pytest.raises(migrations.InterruptedFirstStartError) as raised:
            migrations.run_migrations(path)
    assert str(raised.value) == 'compatible schema is missing required index ix_message_deliveries_turn'


def _failure():
    driver = sqlite3.OperationalError('duplicate column name: queue_hold_state')
    return sa_exc.OperationalError('ALTER TABLE agent_sessions', {}, driver)


def _fail_upgrade(monkeypatch, error, before_error=None):
    def fail(*args, **kwargs):
        if before_error is not None:
            before_error()
        raise error

    monkeypatch.setattr(migrations, '_run_migrations_locked', fail)
    monkeypatch.setattr(migrations, '_startup_head', lambda: None)


def _files(path):
    return {p.name: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes()) for p in path.parent.glob(path.name + '*')}


@pytest.mark.parametrize('case', [
    'empty', 'ordinary-row', 'metadata', 'additional-stamp', 'wrong-stamp', 'view', 'missing-marker',
    'wal', 'shm', 'journal', 'private', 'stage', 'historical', 'changed', 'unreadable', 'similar', 'wrong-type',
])
def test_failure_evidence_is_read_only_and_conservative(registry, monkeypatch, case):
    error = _failure()
    revision = 'head'
    before_error = None
    if case == 'stage':
        registry = registry.rename(registry.with_name('.vibe.sqlite.building-' + 'a' * 32))
    elif case == 'historical':
        revision = '20260801_0044'
    elif case == 'similar':
        error = sa_exc.OperationalError(str(error.orig), {}, sqlite3.OperationalError(str(error.orig) + '_other'))
    elif case == 'wrong-type':
        error = RuntimeError(str(error.orig))
    elif case == 'changed':
        replacement = registry.with_name('replacement')
        replacement.write_bytes(registry.read_bytes())
        def before_error():
            replacement.replace(registry)
    elif case == 'unreadable':
        def deny(*args, **kwargs):
            raise sqlite3.OperationalError('cannot read')
        monkeypatch.setattr(sqlite3, 'connect', deny)
    elif case == 'private':
        private = paths.get_mobile_sqlite_path()
        private.parent.mkdir(exist_ok=True)
        private.touch()
    elif case in ('wal', 'shm', 'journal'):
        registry.with_name(f'{registry.name}-{case}').write_bytes(b'preserve')
    elif case != 'empty':
        with closing(sqlite3.connect(registry)) as db:
            db.executescript({
                'ordinary-row': 'CREATE TABLE "other""table"(n); INSERT INTO "other""table" VALUES (1)',
                'metadata': "INSERT INTO state_meta VALUES ('other','true','now')",
                'additional-stamp': "INSERT INTO alembic_version VALUES ('20260801_0044')",
                'wrong-stamp': "UPDATE alembic_version SET version_num='20260809_0049'",
                'view': 'CREATE VIEW uncertain AS SELECT 1',
                'missing-marker': 'DELETE FROM state_meta',
            }[case])
    _fail_upgrade(monkeypatch, error, before_error)
    before = _files(registry)
    with pytest.raises(Exception) as raised:
        migrations.run_migrations(registry, revision=revision)
    if case == 'empty':
        assert isinstance(raised.value, migrations.InterruptedFirstStartError)
        assert raised.value.__cause__ is error
    else:
        assert raised.value is error
    if case != 'changed':
        assert _files(registry) == before


def test_live_wal_is_neither_ignored_nor_checkpointed(registry, monkeypatch):
    error = _failure()
    _fail_upgrade(monkeypatch, error)
    with closing(sqlite3.connect(registry)) as writer:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute("INSERT INTO state_meta VALUES ('user','true','now')")
        writer.commit()
        before = _files(registry)
        assert before['vibe.sqlite-wal'][2]
        with pytest.raises(sa_exc.OperationalError) as raised:
            migrations.run_migrations(registry)
        assert raised.value is error
        assert _files(registry) == before


def _stub_service_main_environment(monkeypatch, tmp_path):
    from types import SimpleNamespace

    import main as service_main
    from core import managed_skills, process_diagnostics
    from vibe import device_cutover_handoff

    config = SimpleNamespace(
        platform='avibe',
        runtime=SimpleNamespace(default_cwd=str(tmp_path), log_level='INFO'),
        ui=SimpleNamespace(setup_host='127.0.0.1', setup_port=5123, open_browser=False),
        has_configured_platform_credentials=lambda: True,
    )
    for name in (
        'observe_service_startup',
        'raise_open_file_limit',
        'setup_logging',
        'shutdown_service_logging',
        'acquire_service_instance_lock',
        'release_service_instance_lock',
        'start_macos_session_diagnostics',
    ):
        monkeypatch.setattr(service_main, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(device_cutover_handoff, 'previous_service', lambda: ())
    monkeypatch.setattr(managed_skills, 'prepare_builtin_skills', lambda: None)
    monkeypatch.setattr(process_diagnostics, 'log_process_snapshot', lambda *_: None)
    monkeypatch.setattr(service_main, 'load_config', lambda: config)
    return service_main, config


@pytest.mark.parametrize('exit_stage', ['during_spawn', 'during_readiness'])
def test_cut_database_reaches_terminal_and_desktop_receipts_end_to_end(
    registry, monkeypatch, tmp_path, capsys, exit_stage
):
    import json
    import os

    from vibe import cli, desktop_startup

    service_main, config = _stub_service_main_environment(monkeypatch, tmp_path)
    before = _files(registry)
    expected_path = str(registry.resolve())
    expected_text = (
        'The first start was cut off. The database is still empty, so nothing is lost. '
        f'Move this file somewhere else, then start Avibe again: {expected_path}'
    )

    def run_service_until_refusal():
        with pytest.raises(SystemExit) as exited:
            service_main.main()
        assert exited.value.code == 1

    monkeypatch.setattr(cli, '_ensure_config', lambda: config)
    monkeypatch.setattr(cli, '_handover_superseded_desktop_runtime', lambda **_: 0)
    monkeypatch.setattr(runtime, 'claim_desktop_runtime_start', lambda: None)
    monkeypatch.setattr(runtime, 'offline_maintenance_holds_service_lock', lambda: False)
    monkeypatch.setattr(runtime, 'roll_back_start', lambda *_: None)
    monkeypatch.setattr(runtime, 'write_status', lambda *_: None)
    monkeypatch.setattr(cli, '_write_status', lambda *_: None)

    def start_and_exit(*, start_info, **_):
        start_info.capture(os.getpid(), reused=False)
        run_service_until_refusal()
        if exit_stage == 'during_spawn':
            raise RuntimeError(f'Vibe service process pid={os.getpid()} exited')
        return os.getpid()

    monkeypatch.setattr(runtime, 'start_service', start_and_exit)
    monkeypatch.setattr(runtime, 'start_ui', lambda *args, **kwargs: os.getpid() + 1)
    monkeypatch.setattr(runtime, 'wait_for_service_ready', lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime, 'wait_for_desktop_startup_ready', lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime, 'pid_alive', lambda _: False)

    # Terminal (`vibe` / `vibe start`): exact English guidance on stderr, exit 1, no traceback.
    assert cli._start_from_cli(open_browser=False) == 1
    captured = capsys.readouterr()
    assert captured.err.strip() == expected_text
    assert 'Traceback' not in captured.err
    assert '@avibe-desktop-start:' not in captured.out
    assert _files(registry) == before

    # New Desktop shell (receipt v4) gets the dedicated code and path; older shells (v1-v3)
    # get today's v1 runtime_not_ready fallback so they never fail frame parsing.
    for version in (1, 2, 3, 4):
        assert cli._start_from_cli(
            open_browser=False, desktop_receipt=True, desktop_receipt_version=version
        ) == 1
        captured = capsys.readouterr()
        assert captured.err.strip() == expected_text
        frame = json.loads(captured.out.strip().removeprefix(desktop_startup.DESKTOP_START_RECEIPT_PREFIX))
        base = {'origin': 'http://127.0.0.1:5123', 'outcome': 'failed'}
        if version < 4:
            assert frame == {**base, 'schema_version': 1, 'reason': 'runtime_not_ready'}
        else:
            assert frame == {
                **base,
                'schema_version': 4,
                'reason': 'interrupted_first_start',
                'path': expected_path,
            }

    # An unsafe path on v4 also degrades cleanly to v1 runtime_not_ready.
    unsafe = desktop_startup.desktop_start_receipt_line(
        origin='http://127.0.0.1:5123',
        outcome='failed',
        reason='interrupted_first_start',
        schema_version=4,
        path='/tmp/bad\npath',
    )
    assert json.loads(unsafe.removeprefix(desktop_startup.DESKTOP_START_RECEIPT_PREFIX)) == {
        'schema_version': 1,
        'outcome': 'failed',
        'origin': 'http://127.0.0.1:5123',
        'reason': 'runtime_not_ready',
    }
    assert _files(registry) == before


def test_other_database_start_failure_stays_unchanged(registry, monkeypatch, tmp_path, capsys):
    import json
    import os

    from vibe import cli, desktop_startup

    # Add a user row so migration fails with an ordinary OperationalError, NOT InterruptedFirstStartError.
    with closing(sqlite3.connect(registry)) as db:
        db.executescript('CREATE TABLE "other_table"(n); INSERT INTO "other_table" VALUES (1)')
        db.commit()

    service_main, config = _stub_service_main_environment(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, '_ensure_config', lambda: config)
    monkeypatch.setattr(cli, '_handover_superseded_desktop_runtime', lambda **_: 0)
    monkeypatch.setattr(runtime, 'claim_desktop_runtime_start', lambda: None)
    monkeypatch.setattr(runtime, 'offline_maintenance_holds_service_lock', lambda: False)
    monkeypatch.setattr(runtime, 'roll_back_start', lambda *_: None)
    monkeypatch.setattr(runtime, 'write_status', lambda *_: None)
    monkeypatch.setattr(cli, '_write_status', lambda *_: None)

    def start_and_fail(*, start_info, **_):
        start_info.capture(os.getpid(), reused=False)
        with pytest.raises(SystemExit) as exited:
            service_main.main()
        assert exited.value.code == 1
        raise RuntimeError(f'Vibe service process pid={os.getpid()} exited')

    monkeypatch.setattr(runtime, 'start_service', start_and_fail)

    with pytest.raises(RuntimeError, match='exited'):
        cli.cmd_start(open_browser=False)
    assert runtime.service_start_failure() is None

    with pytest.raises(RuntimeError, match='exited'):
        cli.cmd_start(open_browser=False, desktop_receipt=True, desktop_receipt_version=4)
    frame = json.loads(capsys.readouterr().out.strip().removeprefix(desktop_startup.DESKTOP_START_RECEIPT_PREFIX))
    assert frame == {
        'schema_version': 1,
        'outcome': 'failed',
        'origin': 'http://127.0.0.1:5123',
        'reason': 'runtime_not_ready',
    }
