"""Create released device state using the branch's retained pre-cut writers."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import sqlite3

import pytest


@pytest.fixture
def released_device_data(tmp_path, monkeypatch):
    from config import paths
    from core import device_channel_release
    from storage.mobile_store import MobileStore

    def seed(registry=None, *, kind='health'):
        registry = paths.get_sqlite_state_path() if registry is None else registry
        assert registry.resolve().is_relative_to(tmp_path.resolve())
        # Set up the released representation, then restore the caller's build
        # before it selects a target or attempts the guarded operation.
        with monkeypatch.context() as released:
            released.setattr(device_channel_release, 'SHIPS_V1', False)
            if kind == 'health':
                private = registry.parent / 'mobile' / 'mobile.sqlite3'
                store = MobileStore(private)
                who = {'id': 'fixture-instance', 'name': 'Fixture', 'owner': 'owner@test.invalid', 'owner_subject': 'owner'}
                request, _ = store.create_request('health.connect', who, names=['steps'])
                pairing = store.issue_pairing(request['id'], who)
                store.pair(dict(pairing_code=pairing['pairing_code'], device_name='Fixture phone',
                                platform='ios', app_version='1', metrics=['steps']), who)
                with store.transaction(read_only=True) as db:
                    assert db.execute('SELECT 1 FROM devices').fetchone()
                assert private.is_file()
                return
            assert kind == 'alarm' and registry == paths.get_sqlite_state_path()
            from storage import system_schedule_service
            from storage.importer import ensure_sqlite_state
            from storage.sessions_service import SQLiteSessionsService

            ensure_sqlite_state()
            with closing(SQLiteSessionsService(registry)) as sessions:
                sid = sessions.reserve_standalone_agent_session(agent_backend='codex', session_anchor='guarded-alarm')
            now = datetime.now(timezone.utc)
            system_schedule_service.create_operation(session_id=sid, instance_id='instance', operation_id='guarded-alarm',
                kind='alarm', title='Test alarm', time_zone='UTC', fire_at=(now + timedelta(days=1)).isoformat(), now=now)
            with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
                assert db.execute('SELECT operation_id FROM system_schedule_operations').fetchall() == [('guarded-alarm',)]
    return seed
