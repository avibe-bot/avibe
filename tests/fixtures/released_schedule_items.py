"""Exercise the released writer, not a hand-built attempt table. Run only in a disposable home."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys


def main(tree, home, *, promote=True, scenario=''):
    assert Path.cwd() == Path.home() == home and Path(os.environ['AVIBE_HOME']) == home / 'instance'
    sys.path.insert(0, str(tree))

    def isolate(event, args):
        if event in {'socket.connect', 'socket.getaddrinfo', 'subprocess.Popen', 'os.system'}:
            raise PermissionError('no external effects')

    sys.addaudithook(isolate)
    from storage import device_registry as registry, system_schedule_service as service
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import agent_sessions

    assert Path(service.__file__).resolve().is_relative_to(tree)
    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    now = datetime.now(timezone.utc)
    stamp = int(now.timestamp())
    sid = 'before-signout' if scenario == 'claim-after-return' else 'signed'
    identity = dict(browser_session_id=sid, sub='subject', auth_time=stamp, email='owner@example.invalid', exp=stamp+2000)
    registry.record_session('binding', identity, 'owner', dict(kind='iphone_app'), expires_at=stamp+4000, now=stamp, fresh=True)
    with engine.begin() as db:
        db.execute(agent_sessions.insert().values(id='source',agent_backend='fixture',agent_variant='fixture',session_anchor='source',
                   native_session_id='source',status='active',metadata_json='{}',created_at=now.isoformat(),updated_at=now.isoformat()))
    session = dict(instance_id='instance', session_id='source')
    phone = dict(instance_id='instance', device_id='ledger', now=now)
    viewer = ('binding','subject',True,sid)
    intent = dict(kind='alarm', title='Shared', time_zone='UTC', fire_at=(now+timedelta(days=1)).isoformat())
    outputs = {}
    # Nobody has reported an installation yet: one first claim must be promoted by the real registry writer.
    def return_phone():
        nonlocal sid, viewer
        with engine.begin() as db:
            registry.revoke_sid(db, sid, stamp+4000, stamp)
        sid = 'returned' if sid == 'signed' else 'signed'
        registry.record_session('binding', {**identity, 'browser_session_id':sid}, 'owner', dict(kind='iphone_app'),
                                expires_at=stamp+4000, now=stamp, fresh=True)
        assert registry.describe_self('binding','subject',sid,dict(installation_id='first',kind='iphone_app',
                                      display_name='Shared name',schedule_alias='ledger'),stamp) == 200
        viewer = ('binding', 'subject', True, sid)

    if scenario == 'one-alarm':
        service.create_operation(**session, **intent, operation_id='only-alarm', now=now)
        return
    if scenario == 'empty':
        assert registry.describe_self('binding','subject',sid,dict(installation_id='first',kind='iphone_app',
                                      display_name='Shared name',schedule_alias='ledger'),stamp) == 200
        return
    keys = ['a','b','unregistered','late','removing','open']
    if scenario == 'mixed':
        keys[1:1] = ['a-bad-title','a-bad-receipt','a-bad-id','bad-seal','bad-publication']
    if scenario == 'notice':
        keys[2:2] = ['denied','uncertain','contradiction']
    for key in keys:
        item = {**intent, 'title':'Buy eggs\nand\tmilk'} if key == 'a' and scenario == 'mixed' else intent
        service.create_operation(**session, **item, operation_id=key, now=now)
        if scenario == 'claim-after-return' and key == 'a':
            assert registry.describe_self('binding','subject',sid,dict(installation_id='first',kind='iphone_app',
                                          display_name='Shared name',schedule_alias='ledger'),stamp) == 200
            return_phone()
        if key == 'open':
            break
        c = service.claim_next(**phone, device_viewer=None if key=='unregistered' else viewer)
        request = c['request']
        assert request['operationId'] == key
        if key == 'late':
            service.cancel_operation(**session, operation_id=key, now=now)
        receipt = dict(contract=1, requestId=request['requestId'], operationId=key, kind='alarm', state='scheduled',
                       systemIdentifier='os-'+key, fireAt=request['fireAt'], timeZone='UTC', authorization='authorized', error=None)
        if key != 'late' or scenario != 'notice':
            service.record_receipt(**phone, lease_token=c['leaseToken'], receipt=receipt)
        outputs[key] = request['requestId']
        if key == 'a' and promote:
            assert registry.describe_self('binding','subject',sid,dict(installation_id='first',kind='iphone_app',
                                          display_name='Shared name',schedule_alias='ledger'),stamp) == 200
        if scenario == 'notice' and key in ('denied','uncertain','contradiction'):
            service.cancel_operation(**session,operation_id=key,now=now)
            cancel = service.claim_next(**phone,device_viewer=viewer,allow_create=False)
            assert cancel['request']['operationId']==key
            state = 'permission_denied' if key=='denied' else 'failed'
            service.record_receipt(**phone, lease_token=cancel['leaseToken'], receipt={**receipt,
                'requestId':cancel['request']['requestId'],'state':state,'systemIdentifier':None,
                'fireAt':None, 'timeZone':None, 'error':{'code':state,'message':'Fixture refusal'}})
        if key == 'late':
            removal = service.claim_next(**phone, device_viewer=viewer)
            service.record_receipt(**phone, lease_token=removal['leaseToken'],receipt={**receipt,
                    'requestId':removal['request']['requestId'],'state':'cancelled','systemIdentifier':None})
    service.cancel_operation(**session,operation_id='removing',now=now)
    assert service.claim_next(**phone,device_viewer=viewer,allow_create=False)['request']['operationId']=='removing'
    # The unissued removal must not wipe out a confirmed set or reset its counter.
    service.cancel_operation(**session,operation_id='a',now=now)
    if scenario == 'notice':
        for key in ('unregistered','denied','uncertain','contradiction'):
            service.cancel_operation(**session, operation_id=key, now=now)
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE system_schedule_attempts SET receipt_json=json_set(receipt_json,'$.state','cancelled',"
                               "'$.fireAt','2000-01-01T00:00:00.000Z') WHERE operation_id='contradiction' AND action='cancel' AND generation=1")
    if scenario == 'mixed':
        with engine.begin() as db:
            # Malformed TEXT in otherwise readable artificial migration input. A BLOB is not TEXT.
            db.exec_driver_sql("UPDATE system_schedule_operations SET title=CAST(X'FF' AS TEXT) WHERE operation_id='a-bad-title'")
            db.exec_driver_sql("UPDATE system_schedule_attempts SET receipt_json=CAST(X'FE' AS TEXT) WHERE operation_id='a-bad-receipt'")
            # A released scope identifier is also a per-item value, not structural damage.
            db.exec_driver_sql("UPDATE system_schedule_operations SET session_id=CAST(X'FB' AS TEXT) WHERE operation_id='a-bad-id'")
            db.exec_driver_sql("UPDATE system_schedule_attempts SET receipt_json='{' WHERE operation_id='bad-seal'")
            assert db.exec_driver_sql('PRAGMA integrity_check').scalar()=='ok'
    if scenario == 'pruned-return':
        from storage import device_activity
        return_phone()
        device_activity.prune(engine, stamp + 91*86400)
        with engine.connect() as db:
            assert not db.exec_driver_sql("SELECT 1 FROM device_activity_events WHERE kind='signedOut'").first()
    (home/'ids.json').write_text(json.dumps(outputs))


if __name__ == '__main__':
    main(*(Path(s).resolve() for s in sys.argv[1:3]), promote='--session-only' not in sys.argv[3:],
         scenario=next((s[2:] for s in sys.argv[3:] if s != '--session-only'), ''))
