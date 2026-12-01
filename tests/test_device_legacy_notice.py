"""The old callback producer can die on either side of its Run commit. Never enqueue its replacement."""
import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from config.v2_config import V2Config
from storage import device_legacy_notice as notices
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.mobile_store import MobileStore
from storage.models import agent_sessions, agent_runs, messages, state_meta
from tests.fixtures.device_legacy_upgrade import seal_home  # noqa: F401


def test_schedule_notice_facts_do_not_require_attachment(tmp_path, monkeypatch, seal_home):
    from tests.test_device_legacy_cut import released_home
    from storage.device_legacy_cut import readonly, ATTEMPTS
    released_home(tmp_path,'v3.2.9',monkeypatch,'released_schedule_items.py','--notice')
    src = seal_home()
    # Neither classification nor publication has run. Only the frozen timeline can tell us why.
    facts = {n.request:n.reason for n in notices._schedules(src)}
    with readonly(src.main) as main:
        def attempt(key, action):
            return main.execute(f'SELECT * FROM {ATTEMPTS} WHERE operation_id=? AND action=?',(key,action)).fetchone()
        late = attempt('late','create')
        assert late['claim_state']=='claimed' and late['receipt_json'] is None and late['request_id'] not in facts
        assert facts[attempt('unregistered','cancel')['request_id']]=='schedule_remove_unissued_last_set'
        for key,reason in [('denied','schedule_remove_unissued_last_set'),('uncertain','schedule_remove_unissued')]:
            first, second = main.execute(f"SELECT * FROM {ATTEMPTS} WHERE operation_id=? AND action='cancel' ORDER BY generation",(key,))
            assert first['lease_token'] and first['receipt_json'] and not second['lease_token']
            assert facts[second['request_id']] == reason
        from storage import device_legacy_schedule_evidence as proof
        from storage.device_legacy_cut import OPS
        import json
        import pytest
        op = main.execute(f'SELECT * FROM {OPS} WHERE operation_id=?',('denied',)).fetchone()
        cancel = main.execute(f"SELECT * FROM {ATTEMPTS} WHERE operation_id=? AND action='cancel' AND generation=1",('denied',)).fetchone()
        original = json.loads(cancel['receipt_json'])
        for delta in ({'fireAt':'2000-01-01T00:00:00.000Z'}, {'timeZone':'Asia/Tokyo'}, {'state':'cancelled'},
                      {'operationId':'wrong'}, {'requestId':'wrong'}, {'kind':'reminder'}):
            with pytest.raises(proof.Unproved):
                proof.receipt({**dict(cancel),'receipt_json':json.dumps({**original,**delta})},op)
        for state in ('scheduled','user_denied'):
            value = {**original,'state':state,'systemIdentifier':'native-fixture'}
            with pytest.raises(proof.Unproved):
                proof.receipt({**dict(cancel),'terminal_state':state,'receipt_json':json.dumps(value)},op)
        created = attempt('denied','create')
        assert proof.receipt({**dict(created),'terminal_state':'cancelled'},op)['state']=='scheduled'
        with pytest.raises(proof.Unproved):
            proof.receipt({**dict(created),'terminal_state':'failed'},op)
        for name in ('fireAt','timeZone'):
            with pytest.raises(proof.Unproved):
                proof.receipt({**dict(created),'receipt_json':json.dumps({**json.loads(created['receipt_json']),name:None})},op)
        contradictory = main.execute(f'SELECT request_id FROM {ATTEMPTS} WHERE operation_id=?',('contradiction',)).fetchall()
        assert all(r[0] not in facts for r in contradictory)
    # The disposition itself is private staging; no link attachment or
    # registry writer is required to quarantine contradictory evidence.
    from storage.device_legacy_cut import stage_items
    assert stage_items(src)
    with src.mobile_store().transaction(read_only=True) as private:
        assert private.execute('SELECT outcome FROM channel_legacy_items WHERE id=?',('contradiction',)).fetchone()[0]=='quarantine'


@pytest.mark.parametrize('seal_home', ['full','slice'], indirect=True)
def test_notice_debt_is_exact_and_crash_safe(seal_home,monkeypatch):
    from storage import mobile_store
    monkeypatch.setattr(mobile_store,'publish_mobile_schedule_changed',lambda:None)
    ensure_sqlite_state()
    store = MobileStore()
    engine = get_cached_sqlite_engine()
    now = datetime.now(timezone.utc).isoformat()
    cases = ['owed', 'committed', 'mismatch', 'conflict', 'archived', 'deleted', 'sent', 'consumed','optout','succeeded','collected']
    by_case = {}
    for case in cases:
        dest = 'dest-'+case
        with engine.begin() as reg:
            if case != 'deleted':
                reg.execute(agent_sessions.insert().values(id=dest,agent_backend='fixture',agent_variant='fixture',session_anchor=dest,
                        native_session_id=dest,status='archived' if case=='archived' else 'active',metadata_json='{}',created_at=now,updated_at=now))
        req,_ = store.create_request('health.connect', dict(id='inst',owner='fixture',name='Fixture'),
                                     callback_session=dest if case!='optout' else None)
        rid = req['id']
        by_case[case] = rid
        with store.transaction() as db:
            run, = db.execute('SELECT callback_run FROM requests WHERE id=?',(rid,)).fetchone()
            # Allow the released writer to create the next request rather than coalesce it.
            db.execute("UPDATE requests SET state=?,callback_state=?,ended_at=? WHERE id=?",(
                'succeeded' if case=='succeeded' else 'failed',case if case in ('sent','consumed') else 'pending',
                '2001-01-01T00:00:00+00:00' if case=='collected' else now,rid))
        if case in ('committed','mismatch','conflict'):
            with engine.begin() as reg:
                reg.execute(agent_runs.insert().values(id=run,run_type='agent_run',source_kind='callback',source_actor='mobile:'+rid,
                            session_id=dest if case in ('committed','conflict') else 'other',callback_session_id=dest,status='failed',
                            created_at=now,updated_at=now,metadata_json='{}'))
                if case == 'conflict':
                    reg.execute(agent_runs.insert().values(id='other-run',run_type='agent_run',source_kind='callback',
                                source_actor='mobile:'+rid,session_id=dest,created_at=now,updated_at=now,status='failed',metadata_json='{}'))
    store.cleanup()
    with store.transaction() as db:
        db.execute("UPDATE requests SET state='claimed',ended_at=NULL WHERE id IN (?,?)",(by_case['owed'],by_case['optout']))
        assert not db.execute('SELECT 1 FROM requests WHERE id=?',(by_case['collected'],)).fetchone()
    source = seal_home()
    store = source.mobile_store()
    assert notices.stage(source)
    with engine.begin() as reg:
        reg.execute(agent_sessions.insert().values(id='dest-deleted',agent_backend='fixture',agent_variant='fixture',
                    session_anchor='later',native_session_id='later',status='active',metadata_json='{}',created_at=now,updated_at=now))
        reg.execute(agent_sessions.update().where(agent_sessions.c.id=='dest-archived').values(status='active'))
        # Even a Run collected since the cut proves the committed callback.
        reg.execute(agent_runs.delete().where(agent_runs.c.session_id.in_(['dest-committed','dest-conflict'])))
    # An append before a failed receipt insert must roll back with it. Released
    # predecessors never wrote cut receipts, so a language-less append isn't legacy.
    digest = hashlib.sha256((source.cut+':'+by_case['owed']).encode()).hexdigest()
    key = 'device.legacy.notice.v1:'+digest
    marker = state_meta.c.key == key
    mid = 'msg_'+digest
    preference = Mock(side_effect=FileNotFoundError('no test preference yet'))
    monkeypatch.setattr(V2Config, 'load', preference)
    notices.reconcile(source,engine)
    with store.transaction(read_only=True) as db:
        states = dict(db.execute('SELECT request,settled FROM channel_legacy_notices'))
        assert states[by_case['owed']] == 0 and states[by_case['archived']] == 1
    with engine.connect() as reg:
        assert reg.scalar(select(messages.c.id).where(messages.c.source == 'device_update')) is None

    def read_preference():
        with closing(sqlite3.connect(source.main, timeout=0)) as other:
            other.execute('BEGIN IMMEDIATE')
            other.rollback()
        return SimpleNamespace(language='zh')

    preference.side_effect = read_preference
    with engine.begin() as reg:
        reg.exec_driver_sql(f"CREATE TRIGGER refuse_receipt BEFORE INSERT ON state_meta WHEN NEW.key='{key}' "
                            "BEGIN SELECT RAISE(ABORT, 'fixture: lost receipt'); END")
    notices.reconcile(source,engine)
    with engine.begin() as reg:
        assert reg.scalar(select(messages.c.id).where(messages.c.id == mid)) is None
        assert reg.scalar(select(state_meta.c.value_json).where(marker)) is None
        reg.exec_driver_sql('DROP TRIGGER refuse_receipt')
    with store.transaction(read_only=True) as db:
        assert db.execute('SELECT settled FROM channel_legacy_notices WHERE request=?',(by_case['owed'],)).fetchone()[0] == 0
    preference.reset_mock()
    notices.reconcile(source,engine)
    with engine.connect() as reg:
        original = reg.execute(select(messages.c.session_id,messages.c.type,messages.c.content_text,
                                      messages.c.content_json).order_by(messages.c.session_id)).all()
        assert [r.session_id for r in original] == ['dest-owed','dest-succeeded']
        for row in original:
            case = row.session_id.removeprefix('dest-')
            assert row.type == 'notify' and by_case[case] in row.content_text and '健康' in row.content_text
            assert '`vibe device health status`' in row.content_text and json.loads(row.content_json) == {'text':row.content_text}
        saved = reg.scalar(select(state_meta.c.value_json).where(marker))
        assert json.loads(saved) == {'disposition':'appended', 'language':'zh'}
    preference.assert_called_once_with()
    with store.transaction() as db:
        assert db.execute('SELECT state FROM requests WHERE id=?',(by_case['owed'],)).fetchone()[0]=='expired'
        assert {r[0] for r in db.execute('SELECT request FROM channel_legacy_notices WHERE settled=0')} == {by_case['mismatch'],by_case['conflict']}
        assert db.execute('SELECT state FROM requests WHERE id=?',(by_case['optout'],)).fetchone()[0]=='expired'
        db.execute('UPDATE channel_legacy_notices SET settled=0')  # crash before the private checkpoint
    preference.reset_mock()
    preference.side_effect = None
    preference.return_value = SimpleNamespace(language='en')
    assert notices.stage(source)
    notices.reconcile(source,engine)
    preference.assert_not_called()
    with engine.connect() as reg:
        assert original == reg.execute(select(messages.c.session_id,messages.c.type,messages.c.content_text,
                                              messages.c.content_json).order_by(messages.c.session_id)).all()
        assert list(reg.scalars(select(agent_runs.c.session_id))) == ['other']
    # Simulate a receipt decoder exceeding its depth limit, without building a
    # large input. Order the two real appended requests by the reconciler's cursor.
    first, sibling = sorted([by_case['owed'], by_case['succeeded']])
    first_key = 'device.legacy.notice.v1:' + hashlib.sha256((source.cut+':'+first).encode()).hexdigest()
    with engine.begin() as reg:
        receipt = reg.scalar(select(state_meta.c.value_json).where(state_meta.c.key == first_key))
        reg.execute(state_meta.update().where(state_meta.c.key == first_key).values(value_json='"fixture-depth-limit"'))
    with store.transaction() as db:
        db.execute('UPDATE channel_legacy_notices SET settled=0 WHERE request IN (?,?)',(first,sibling))
    def decode(value):
        if value == '"fixture-depth-limit"':
            raise RecursionError('fixture: receipt exceeds decoder depth')
        return json.loads(value)
    with monkeypatch.context() as patch:
        patch.setattr(notices, 'json', SimpleNamespace(loads=decode, dumps=json.dumps))
        for _ in range(2):
            notices.reconcile(source,engine)
            with store.transaction(read_only=True) as db:
                assert [tuple(row) for row in db.execute('SELECT request,settled FROM channel_legacy_notices '
                        'WHERE request IN (?,?) ORDER BY request',(first,sibling))] == [(first,0),(sibling,1)]
            with engine.connect() as reg:
                assert original == reg.execute(select(messages.c.session_id,messages.c.type,messages.c.content_text,
                                                      messages.c.content_json).order_by(messages.c.session_id)).all()
    with engine.begin() as reg:
        reg.execute(state_meta.update().where(state_meta.c.key == first_key).values(value_json=receipt))
    notices.reconcile(source,engine)
    preference.assert_not_called()
    with store.transaction() as db:
        assert {r[0] for r in db.execute('SELECT request FROM channel_legacy_notices WHERE settled=0')} == {by_case['mismatch'],by_case['conflict']}
        db.execute('UPDATE channel_legacy_notices SET settled=0 WHERE request=?',(by_case['owed'],))
    # Inject impossible/corrupt markers. Even English (valid but wrong for this
    # exact committed row) cannot certify it, and no current preference repairs it.
    for bad in ('appended', {'disposition':'appended'}, {'disposition':'appended','language':'xx'},
                {'disposition':'appended','language':'en'}, 'suppressed'):
        with engine.begin() as reg:
            reg.execute(state_meta.update().where(marker).values(value_json=json.dumps(bad)))
        notices.reconcile(source,engine)
        with store.transaction(read_only=True) as db:
            assert db.execute('SELECT settled FROM channel_legacy_notices WHERE request=?',(by_case['owed'],)).fetchone()[0] == 0
    with engine.begin() as reg:
        reg.execute(state_meta.delete().where(marker))
    notices.reconcile(source,engine)
    with store.transaction(read_only=True) as db:
        assert db.execute('SELECT settled FROM channel_legacy_notices WHERE request=?',(by_case['owed'],)).fetchone()[0] == 0
    preference.assert_not_called()
