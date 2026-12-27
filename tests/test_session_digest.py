from datetime import datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace

from alembic import command
import pytest
from sqlalchemy import create_engine

from core.handlers.session_digest import handle
from storage import migrations, session_digest as store
from storage.models import agent_sessions, metadata, session_digest_runs


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    engine = create_engine('sqlite:///' + str(tmp_path / 'state.db'))
    metadata.create_all(engine)
    with engine.begin() as conn:
        for sid, backend in [('parent', 'vibey'), ('other', 'codex')]:
            conn.execute(agent_sessions.insert().values(id=sid, session_anchor=sid, native_session_id=sid,
                status='active', agent_backend=backend, agent_variant='default', metadata_json='{}',
                created_at='now', updated_at='now'))
    yield engine
    engine.dispose()


def test_older_settings_writer_preserves_future_sections_and_enforces_integer_period(engine):
    # Keeping the digest knob in a separate write would erase future feature sections on rollback.
    with engine.begin() as conn:
        assert store.settings(conn) == {'enabled': False, 'digest': {'digest_cooldown_minutes': 10},
                                        'rooms': {'enabled': False}}
        future = {'enabled': True, 'digest': {'threshold': 42}, 'wake': {'enabled': False}}
        conn.exec_driver_sql('INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?)',
                             ('experimental.session-whiteboard', json.dumps(future), 'now'))
        for invalid in (0, -2, 241, False, '10', 1.1):
            with pytest.raises(ValueError):
                store.update_settings(conn, {'digest': {'digest_cooldown_minutes': invalid}})
        assert store.settings(conn)['rooms'] == {'enabled': False}
        store.update_settings(conn, {'rooms': {'enabled': True}})
        store.update_settings(conn, {'digest': {'digest_cooldown_minutes': 1}})
        assert store.settings(conn) == {**future, 'digest': {'threshold': 42, 'digest_cooldown_minutes': 1},
                                        'rooms': {'enabled': True}}


@pytest.mark.parametrize('role', ['owner', 'member', 'viewer'])
def test_whiteboard_api_only_owner_can_patch_rooms_without_changing_other_sections(engine, tmp_path, monkeypatch, role):
    # The storage tests cannot catch a settings route filtering out new sections, or
    # accidentally letting a Viewer cross the read or write boundary.
    from tests.test_source_filter_log import _client
    from vibe import internal_client, ui_server

    controller = SimpleNamespace(agent_service=SimpleNamespace(agents={'vibey': SimpleNamespace(_engine=engine)}))
    client, options = _client(tmp_path, role)
    monkeypatch.setattr(ui_server, '_projects_engine', lambda: engine)
    monkeypatch.setattr(internal_client, 'session_digest', lambda data: handle(controller, data))
    path = '/api/settings/experimental/session-whiteboard'
    if role == 'viewer':
        assert client.get(path, **options).status_code == 403
        assert client.put(path, json={'rooms': {'enabled': True}}, **options).status_code == 403
        return
    before = client.get(path, **options).get_json()
    assert before == {'enabled': False, 'digest': {'digest_cooldown_minutes': 10}, 'rooms': {'enabled': False}}
    for invalid in (None, [], {'enabled': 1}, {'enabled': 'true'}, {'enabled': None}, {'other': False}):
        assert client.put(path, json={'enabled': True, 'rooms': invalid}, **options).status_code == 400
    assert client.get(path, **options).get_json() == before
    patch = {'rooms': {'enabled': True}}
    assert client.put(path, json=patch, **options).get_json() == {**before, **patch}
    assert client.get(path, **options).get_json() == {**before, **patch}


def test_additive_upgrade_replay_and_downgrade_leave_the_parent_intact(tmp_path):
    path = tmp_path / 'test.sqlite'
    old, new = '20261219_0124', '20261219_0125'
    migrations.run_migrations(path, revision=old)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO agent_sessions(id,agent_backend,agent_variant,session_anchor,native_session_id,"
                   "status,metadata_json,created_at,updated_at) VALUES ('old','vibey','default','a','n','active','{}','a','a')")
    migrations.run_migrations(path, revision=new)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO session_status VALUES('old','now','ready',NULL,'{}')")
    command.stamp(migrations.alembic_config(path), old)
    migrations.run_migrations(path, revision=new)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT session_id FROM session_status').fetchone() == ('old',)
    command.downgrade(migrations.alembic_config(path), old)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT id FROM agent_sessions').fetchone() == ('old',)
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='session_status'").fetchone()


def test_digest_run_upgrade_retention_and_downgrade(tmp_path):
    """Old measurements expire via a day index; a boundary-day run and its Session survive."""
    path = tmp_path / 'runs.sqlite'
    parent, head = '20261221_0133', '20261221_0134'
    migrations.run_migrations(path, revision=parent)
    migrations.run_migrations(path, revision=head)
    now = datetime(2026, 12, 21, tzinfo=timezone.utc)
    database = create_engine('sqlite:///' + str(path))
    with database.begin() as conn:
        conn.execute(agent_sessions.insert().values(id='p', session_anchor='p', native_session_id='p',
            status='active', agent_backend='vibey', agent_variant='default', metadata_json='{}',
            created_at='now', updated_at='now'))
        for age in (91, 90):
            at = now - timedelta(days=age)
            conn.execute(session_digest_runs.insert().values(
                id=str(age), session_id='p', started_at=at.isoformat(), finished_at=at.isoformat(), outcome='ready', model='m',
            ))
        plan = [row[3] for row in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + store._PRUNE_RUNS, (now.isoformat(),))]
        assert any('ix_session_digest_runs_day_session (started_at<?)' in line for line in plan), plan
        assert not any('SCAN session_digest_runs' in line or 'TEMP B-TREE' in line for line in plan), plan
    assert store.maintain_runs(database, now=now) == 1
    with database.connect() as conn:
        assert conn.exec_driver_sql('SELECT started_at FROM session_digest_runs').scalar_one() == (now - timedelta(days=90)).isoformat()
    database.dispose()
    command.downgrade(migrations.alembic_config(path), parent)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT id FROM agent_sessions').fetchone() == ('p',)
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='session_digest_runs'").fetchone()


def test_session_reclamation_deletes_the_ledger(engine):
    from sqlalchemy import select
    from storage.sessions_service import RECLAIM_PAUSE, _delete_agent_session_rows

    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO session_status VALUES ('parent','now','ready',NULL,'{}')")
        conn.execute(session_digest_runs.insert().values(
            id='run', session_id='parent', started_at='now', finished_at='now', outcome='ready', model='m',
        ))
        target = select(agent_sessions.c.id).where(agent_sessions.c.id == 'parent')
        assert _delete_agent_session_rows(conn, target, reclaim_mode=RECLAIM_PAUSE, reclaim_reason=None) == 1
        assert not conn.exec_driver_sql('SELECT 1 FROM session_digest_runs').first()
        assert not conn.exec_driver_sql('SELECT 1 FROM session_status').first()


@pytest.mark.asyncio
async def test_controller_rechecks_ipc_role_for_settings(engine):
    from tests.scenarios.permissions.test_cli_invocation_authority import _pair_instance, _snapshot
    _pair_instance()
    controller = SimpleNamespace(agent_service=SimpleNamespace(agents={'vibey': SimpleNamespace(_engine=engine)}))
    local = {'kind': 'local'}
    member = {'kind': 'remote', 'resource_user_context': _snapshot('member')}
    viewer = {'kind': 'remote', 'resource_user_context': _snapshot('viewer')}
    for authority in [None, {}, viewer]:
        assert (await handle(controller, {'authority': authority, 'settings': {'enabled': True}}))['code'] == 'not_owner'
    assert (await handle(controller, {'authority': member, 'settings': {'enabled': True}}))['enabled']
    assert (await handle(controller, dict(authority=local, session_id='parent')))['code'] == 'invalid_payload'
    assert (await handle(controller, {'authority': local, 'settings': {'enabled': True}}))['enabled']
    assert (await handle(None, dict(authority=local, settings={})))['code'] == 'unavailable'
