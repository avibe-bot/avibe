"""The old callback producer can die on either side of its Run commit. Never enqueue its replacement."""
from datetime import datetime, timezone

from sqlalchemy import select

from storage import device_legacy_notice as notices
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.mobile_store import MobileStore
from storage.models import agent_sessions, agent_runs, messages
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
    from storage import device_legacy_attach as attach
    attach.prepare(src,get_cached_sqlite_engine(),1)
    with src.mobile_store().transaction(read_only=True) as private:
        assert private.execute('SELECT outcome FROM channel_legacy_items WHERE id=?',('contradiction',)).fetchone()[0]=='quarantine'


def test_notice_debt_is_exact_and_crash_safe(seal_home,monkeypatch):
    from storage import mobile_store
    monkeypatch.setattr(mobile_store,'publish_mobile_schedule_changed',lambda:None)
    ensure_sqlite_state()
    store = MobileStore()
    engine = get_cached_sqlite_engine()
    now = datetime.now(timezone.utc).isoformat()
    cases = ['owed', 'committed', 'mismatch', 'archived', 'deleted', 'sent', 'consumed','optout','succeeded','collected']
    by_case = {}
    for case in cases:
        dest = 'dest-'+case
        with engine.begin() as reg:
            if case != 'deleted':
                reg.execute(agent_sessions.insert().values(id=dest,agent_backend='fixture',agent_variant='fixture',session_anchor=dest,
                        native_session_id=dest,status='active',metadata_json='{}',created_at=now,updated_at=now))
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
        if case in ('committed','mismatch'):
            with engine.begin() as reg:
                reg.execute(agent_runs.insert().values(id=run,run_type='agent_run',source_kind='callback',source_actor='mobile:'+rid,
                            session_id=dest if case=='committed' else 'other',callback_session_id=dest,status='failed',
                            created_at=now,updated_at=now,metadata_json='{}'))
    store.cleanup()
    with store.transaction() as db:
        db.execute("UPDATE requests SET state='claimed',ended_at=NULL WHERE id=?",(by_case['owed'],))
        assert not db.execute('SELECT 1 FROM requests WHERE id=?',(by_case['collected'],)).fetchone()
    source = seal_home()
    store = source.mobile_store()
    assert notices.stage(source)
    with engine.begin() as reg:
        reg.execute(agent_sessions.update().where(agent_sessions.c.id=='dest-archived').values(status='archived'))
        # Even a Run collected since the cut proves the committed callback.
        reg.execute(agent_runs.delete().where(agent_runs.c.session_id=='dest-committed'))
    notices.reconcile(source,engine)
    with store.transaction() as db:
        assert db.execute('SELECT state FROM requests WHERE id=?',(by_case['owed'],)).fetchone()[0]=='expired'
        assert [r[0] for r in db.execute('SELECT request FROM channel_legacy_notices WHERE settled=0')] == [by_case['mismatch']]
        db.execute('UPDATE channel_legacy_notices SET settled=0')  # crash before the private checkpoint
    assert notices.stage(source)
    notices.reconcile(source,engine)
    with engine.connect() as reg:
        actual = reg.execute(select(messages.c.session_id,messages.c.type,messages.c.content_text)).all()
        assert sorted(actual) == sorted([('dest-'+case,'notify',notices.TEXT[reason].format(id=by_case[case]))
            for case,reason in [('owed','health_ended_at_upgrade'),('succeeded','health_previously_succeeded')]])
        assert reg.execute(select(agent_runs.c.session_id)).all()==[('other',)]
