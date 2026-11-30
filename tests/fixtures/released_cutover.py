"""Cooperative compatibility checkpoints. Only the parent can start a child.

The listener is the released ASGI app's in-process client, NOT a live HTTP
server. No Agent, native worker, network, desktop or external CLI is started.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cutover_observer import event, image, error  # noqa: E402

HOME, ROLE = Path(sys.argv[2]), sys.argv[3]


def checkpoint(name):
    if ROLE in ('waiter','listener'):
        event(HOME, ROLE, 'park-'+name)
    print('fixture:' + name, flush=True)
    assert input() == name
    if ROLE in ('waiter','listener'):
        event(HOME, ROLE, 'resume-'+name)


def interrupted_upload(store, home, mode):
    """Real tagged upload transactions, in an isolated child that will not close SQLite."""
    from storage import mobile_store
    from tests.test_mobile_health import upload_payload
    device = store.active_device()
    checkpoint('writer-ready')  # parent may commit main while this old handle survives
    db = sqlite3.connect(store.path.as_uri()+'?mode=rw', uri=True, isolation_level=None)
    db.row_factory = sqlite3.Row
    assert db.execute('PRAGMA journal_mode='+mode).fetchone()[0] == mode.lower()
    db.execute('PRAGMA wal_autocheckpoint=0')
    db.execute('PRAGMA cache_size=2')
    def upload(seq, day):
        payload = upload_payload(seq=seq, day=day, names=('steps',))
        payload['items'][0]['value'] = {'count':seq}
        return store.upload(device, payload, _writer=db)
    base_image = store.path.read_bytes() if mode == 'WAL' else None
    mobile_store._now = lambda: '2026-11-18T10:00:00+00:00'
    db.execute('BEGIN IMMEDIATE')
    ack = upload(21, '2026-11-18')
    db.commit()
    (home/'last-ack.json').write_text(json.dumps(ack))
    wal = store.path.with_name(store.path.name+'-wal')
    if mode == 'WAL':
        assert store.path.read_bytes() == base_image  # the committed ACK is in WAL only
        committed_bytes = wal.stat().st_size
    mobile_store._now = lambda: '2026-11-19T11:00:00+00:00'
    db.execute('BEGIN IMMEDIATE')
    upload(22, '2026-11-18')  # overwrite an existing day
    upload(23, '2026-11-19')  # and insert a new one; neither may survive
    for _ in range(20):  # spill dirty pages, not merely an unused journal header
        db.execute("INSERT INTO accesses(at,caller,operation,metrics) VALUES('0','spill','test',zeroblob(8192))")
    if mode == 'WAL':
        assert wal.stat().st_size > committed_bytes  # uncommitted frames exist too
    os._exit(0)


def main(tree, home, role):
    assert Path.home() == Path.cwd() == home and Path(os.environ['AVIBE_HOME']) == home / 'instance'
    sys.path.insert(0, str(tree))

    def isolate(event, args):
        if event in {'socket.connect', 'socket.getaddrinfo', 'subprocess.Popen', 'os.system'}:
            raise PermissionError('external effect disabled in device storage fixture')

    sys.addaudithook(isolate)
    from config import paths
    from storage import mobile_store
    from vibe import runtime
    assert Path(mobile_store.__file__).resolve().is_relative_to(tree)
    assert paths.get_sqlite_state_path().is_relative_to(home)
    # These diagnostics are not lock ownership. No host process census.
    runtime.process_start_token = lambda *_: 'test-process'
    runtime.process_create_time = lambda *_: 1
    runtime.get_process_command = lambda *_: 'test-child'
    mobile_store.publish_mobile_schedule_changed = lambda: None
    if role in ('waiter','listener','main','private'):
        def profile(frame, kind, fn):
            path = frame.f_code.co_filename
            if kind in ('c_call','c_return') and fn is os.close and frame.f_code.co_name == '__init__' and path.endswith('/storage/mobile_store.py'):
                event(home,role,'constructor-close-'+kind)
            if kind in ('call','return') and path.endswith('/storage/device_cutover.py') and frame.f_code.co_name in ('_classify','_seal_private','_backup'):
                event(home,role,frame.f_code.co_name+'-'+kind)
        import threading
        threading.setprofile(profile)  # include the released ASGI request threads
        sys.setprofile(profile)
    if role == 'fresh-candidate':
        from storage import device_cutover as cut
        with closing(sqlite3.connect(paths.get_sqlite_state_path().as_uri()+'?mode=ro', uri=True)) as reg:
            reg.execute('BEGIN')
            src = cut.open_paired_source(reg)
            with closing(src.mobile_store().open_reader(timeout=0)) as db:
                event(home,role,'independent',image=image(db))
        return
    if role == 'fresh-released':
        try:
            mobile_store.MobileStore(existing_only=True)
        except Exception as exc:
            event(home,role,'independent',**error(exc))
        else:
            event(home,role,'unexpectedly-opened')
        return
    if role in ('crash-DELETE','crash-WAL'):
        interrupted_upload(mobile_store.MobileStore(existing_only=True), home, role.split('-')[1])
    if role == 'recover-upload':
        from storage import device_cutover as cut
        runtime.acquire_service_instance_lock()
        source = cut.verify_sealed_source()
        ack = json.loads((home/'last-ack.json').read_text())
        assert ack == {'accepted_seq':21, 'received_at':'2026-11-18T10:00:00+00:00'}
        for path in (source.private, source.baseline/'private.sqlite3'):
            with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
                assert db.execute('SELECT device_seq FROM device_private_devices').fetchall() == [(ack['accepted_seq'],)]
                assert db.execute('SELECT metric,synced_at FROM device_private_metric_sync').fetchall() == [('steps',ack['received_at'])]
                days = db.execute('SELECT day,item,received_at FROM device_private_health_days ORDER BY day').fetchall()
                assert [(d,json.loads(i)['value']) for d,i,_ in days] == [('2026-11-17',{'count':987654321}),
                                                                           ('2026-11-18',{'count':21})]
                assert days[-1][2] == ack['received_at']
                assert not db.execute("SELECT 1 FROM device_private_accesses WHERE caller='spill'").fetchone()
        return
    if role in ('v1-producer', 'v1-upgrade'):
        from tests.test_mobile_health import device_for, pair_device, upload_payload
        if role == 'v1-producer':
            store = mobile_store.MobileStore()
            phone, _ = pair_device(store, names=['steps'])
            ack = store.upload(device_for(store, phone), upload_payload(seq=14, names=('steps',)))
            assert ack['accepted_seq'] == 14
            with closing(sqlite3.connect(store.path)) as db:
                assert db.execute('PRAGMA user_version').fetchone() == (1,)
            return
        from storage import device_cutover as cut
        from storage.db import get_cached_sqlite_engine
        from storage.importer import ensure_sqlite_state
        ensure_sqlite_state()
        runtime.acquire_service_instance_lock()
        with get_cached_sqlite_engine().begin() as reg:
            reg.exec_driver_sql('BEGIN IMMEDIATE')
            cut.seal_schedule(reg)
        with cut.verify_sealed_source().mobile_store().transaction(read_only=True) as db:
            row, = db.execute('SELECT day,item,device_seq FROM health_days JOIN devices ON device_id=id')
            assert (row[0], json.loads(row[1])['value'], row[2]) == ('2026-11-18', {'count':987654321}, 14)
        return

    if role.startswith('pair-copy-'):
        from storage import device_cutover as cut
        from storage.db import get_cached_sqlite_engine
        from storage.importer import ensure_sqlite_state
        runtime.acquire_service_instance_lock()
        if role == 'pair-copy-prepare':
            ensure_sqlite_state()
            mobile_store.MobileStore()
            with get_cached_sqlite_engine().begin() as reg:
                reg.exec_driver_sql('BEGIN IMMEDIATE')
                cut.seal_schedule(reg)
            return
        if role == 'pair-copy-interrupt':
            connect = cut._connect
            class MidCopy(sqlite3.Connection):
                def backup(self, dest):
                    super().backup(dest, pages=1, progress=lambda *_: os._exit(73))
            def interrupted(path, mode):
                if path == mobile_store.mobile_store_path() and mode == 'ro':
                    return sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, factory=MidCopy)
                return connect(path, mode)
            cut._connect = interrupted
        elif role == 'pair-copy-published':
            cut._verify_pair = lambda *_: os._exit(74)
        elif role == 'pair-copy-resume':
            cut._backup = lambda *_: sys.exit('re-copied a published pair')
        else:
            raise AssertionError(role)
        cut.verify_sealed_source()
        return

    if role == 'resolve':
        from storage import device_cutover as cut
        assert not runtime.current_process_owns_service_instance()
        with closing(sqlite3.connect(paths.get_sqlite_state_path().as_uri()+'?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            sqlite3.connect = lambda *a, **k: sys.exit('resolver opened SQLite')
            source = cut.open_paired_source(db)
            assert (source.existing_store() is None) == (source.private is None)
        return

    if role == 'busy':
        try:
            runtime.acquire_service_instance_lock()
        except runtime.ServiceAlreadyRunningError:
            return
        raise AssertionError('a second service acquired the lifetime lock')

    if role == 'constructor':
        # Compete for the exact path/lock used inside the released constructor.
        # No DB or registry facts exist yet. The next constructor call must
        # re-open the pathname, not rely on an earlier absence observation.
        from storage.importer import ensure_sqlite_state
        from storage.lock import MigrationFileLock
        from core.mobile_health_contract import MobileError
        ensure_sqlite_state()
        path = mobile_store.mobile_store_path()
        path.parent.mkdir(mode=0o700, exist_ok=True)
        with MigrationFileLock(path.with_suffix('.migration.lock')):
            checkpoint('constructor')
        checkpoint('empty')
        try:
            mobile_store.MobileStore()
        except MobileError as exc:
            assert exc.code == 'private_storage_unavailable'
        else:
            raise AssertionError('released constructor created a database over the sentinel')
        return
    if role in ('main', 'private', 'constructor-busy', 'empty'):
        from storage import device_cutover as cut
        from storage.db import get_cached_sqlite_engine
        runtime.acquire_service_instance_lock()
        if role == 'constructor-busy':
            try:
                with get_cached_sqlite_engine().begin() as db:
                    db.exec_driver_sql('BEGIN IMMEDIATE')
                    cut.seal_schedule(db)
            except cut.CutoverNotReady as exc:
                assert 'busy; retry' in str(exc)
                return
            raise AssertionError('main sealed while the released constructor held its lock')
        if role == 'main':
            with get_cached_sqlite_engine().begin() as db:
                db.exec_driver_sql('BEGIN IMMEDIATE')
                cut.seal_schedule(db)
                db.exec_driver_sql("UPDATE alembic_version SET version_num='fixture_cut'")
            os._exit(0)  # this test-owned service dies after the main COMMIT
        source = cut.verify_sealed_source()
        if role == 'empty':
            assert source.private is None and not (source.baseline / 'private.sqlite3').exists()
            return
        with closing(sqlite3.connect(source.baseline / 'main.sqlite3')) as reg:
            assert reg.execute("SELECT claim_state FROM device_sealed_system_schedule_attempts "
                               "WHERE operation_id='sample'").fetchone() == ('claimed',)
        with closing(sqlite3.connect(source.baseline / 'private.sqlite3')) as db:
            assert db.execute('SELECT device_seq FROM device_private_devices WHERE revoked_at IS NULL').fetchone() == (21,)
        from tests.test_mobile_health import upload_payload
        store = source.mobile_store()
        device = store.active_device()
        payload = upload_payload(seq=22, day='2026-11-19', names=('steps',))
        payload['items'][0]['value']['count'] = 22
        ack22 = store.upload(device, payload)
        event(home,role,'ack22',ack=ack22)
        assert ack22['accepted_seq'] == 22
        return

    from config.v2_config import V2Config
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from tests.test_instance_device_registry import client, listing, login, sign_out
    from tests.test_mobile_health import heart_manifest, upload_payload
    from tests.test_remote_access_vibe_cloud import _session_claims
    from tests.ui_server_test_helpers import csrf_headers
    from vibe import permissions, remote_access, ui_server
    cfg = V2Config.load()
    projection = {'instance': {'id': 'inst_123', 'name': 'Fixture', 'access_mode': 'allowlist'},
                  'access': {'owner': {'email': 'owner@test.invalid', 'user_id': 'owner'}, 'entries': []}}
    permissions.get_current_permissions = lambda *_, **__: SimpleNamespace(source='live', projection=projection)
    ensure_sqlite_state()
    store = mobile_store.MobileStore(existing_only=True)
    if role.startswith('sender'):
        import asyncio
        import threading
        from core.runtime_work import RuntimeWorkSupervisor
        from core.scheduled_tasks import ScheduledTaskService
        from storage.models import agent_sessions
        # Only the final request store is inert. The release selects and claims
        # the callback, resolves the real session, builds the actual enqueue and
        # owns the worker future across shutdown. No Run can execute here.
        runtime.acquire_service_instance_lock()
        stamp = datetime.now(timezone.utc).isoformat()
        with get_cached_sqlite_engine().begin() as db:
            db.execute(agent_sessions.insert().prefix_with('OR IGNORE').values(id='fixture', agent_backend='codex',
                agent_variant='default', session_anchor='fixture', native_session_id='fixture', status='active',
                created_at=stamp, updated_at=stamp, metadata_json='{}'))
        who = {'id':'inst_123','owner':'owner@test.invalid','owner_subject':'owner'}
        if role == 'sender-no-commit':
            req, _ = store.create_request('health.refresh', who, names=['steps'], callback_session='fixture')
            store.cancel_request(req['id'])
        entered, release = threading.Event(), threading.Event()
        def enqueue(*, source_kind, source_actor, run_id, session_id, message, **_):
            assert source_kind == 'callback' and json.loads(message)['kind'] == 'mobile.health.result'
            assert session_id == 'fixture'
            entered.set()
            assert release.wait(60)
            if role == 'sender-no-commit':
                os._exit(0)
            with closing(sqlite3.connect(home / 'queue.sqlite3')) as queue, queue:
                queue.execute('CREATE TABLE receipt(id PRIMARY KEY, actor, destination)')
                queue.execute('INSERT INTO receipt VALUES(?,?,?)', (run_id, source_actor, session_id))
            os._exit(0)  # only this fixture, immediately after commit, before callback_sent

        async def exercise():
            supervisor = RuntimeWorkSupervisor()
            svc = ScheduledTaskService.__new__(ScheduledTaskService)
            svc.controller = SimpleNamespace(runtime_work_supervisor=supervisor)
            svc.request_store = SimpleNamespace(enqueue_agent_run=enqueue)
            task = asyncio.create_task(svc._mobile_maintenance(callbacks_only=True))
            assert await asyncio.to_thread(entered.wait, 30)
            stop = asyncio.create_task(supervisor.stop())
            while not supervisor._stopping:
                await asyncio.sleep(0)
            assert not stop.done() and not task.done()  # actual join, same lifetime lock
            checkpoint('claimed')
            release.set()
            await stop
            raise AssertionError('fixture sender returned without the selected crash')
        asyncio.run(exercise())
        return

    if role == 'waiter':
        from core.handlers import mobile_health
        from vibe import cli, cli_mobile
        # Replace the clock's sleep, not request creation, polling or finalization.
        import time
        mobile_health.time = SimpleNamespace(monotonic=time.monotonic, sleep=lambda _: checkpoint('waiting'))
        args = cli.build_parser().parse_args(['mobile','health','read','--metric','steps','--from','2026-11-17',
            '--to','2026-11-19','--refresh','--wait','120','--no-callback'])
        try:
            cli_mobile.execute(args)
        except Exception as exc:
            event(home,role,'poll-exit',**error(exc))
            checkpoint('waiter-terminal')
            if not isinstance(exc, sqlite3.OperationalError):
                raise
            assert 'no such table: requests' in str(exc)
        else:
            raise AssertionError('released waiter consumed a result across its format fence')
        return

    assert role == 'listener'
    from storage import system_schedule_service as schedule
    from storage.models import agent_sessions
    now = datetime.now(timezone.utc)
    stamp = now.isoformat()
    with get_cached_sqlite_engine().begin() as db:
        db.execute(agent_sessions.insert().prefix_with('OR IGNORE').values(id='fixture', agent_backend='codex', agent_variant='default',
                   session_anchor='fixture', native_session_id='fixture', status='active',
                   created_at=stamp, updated_at=stamp, metadata_json='{}'))
    schedule.create_operation(session_id='fixture', instance_id='inst_123', operation_id='sample', kind='alarm',
                              title='Fixture', fire_at=(now + timedelta(days=1)).isoformat(), time_zone='UTC')
    phone = json.loads((home / 'phone.json').read_text())
    native = ui_server.app.test_client()
    base = '/api/mobile/device/v1/'
    headers = {'Authorization': 'Bearer '+phone['credential']}
    post = {'instance_id':'inst_123', 'device_id':'fixture-phone', 'allow_create':True, 'exclude_lease_tokens':[]}
    def claim():
        return native.post('/api/system-schedule/claim', headers=csrf_headers(native), json=post)
    reply = claim()
    assert reply.status_code == 200 and reply.get_json()['claim']['request']['operationId'] == 'sample'
    # Hold one harmless prepared read on a connection with no active snapshot.
    # The ordinary rollback journal permits no cutover commit under an active reader.
    reader = sqlite3.connect(store.path, isolation_level=None)
    read = 'SELECT device_seq FROM devices WHERE revoked_at IS NULL'
    assert reader.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
    assert reader.execute(read).fetchone() == (20,)
    checkpoint('main')

    # The old listener is STILL the listener. Its shared registry is not sealed.
    cookie = login(cfg, 'owner', 'owner')
    previous = remote_access.same_browser_session(cfg, cookie, 'owner')
    assert previous
    replacement = remote_access.make_session_cookie(cfg, 'owner@test.invalid', 'owner',
                    session_claims=_session_claims(cfg,role='owner'), device_headers={}, previous=previous)
    assert remote_access.same_browser_session(cfg, cookie, 'owner') is None
    c = client(replacement)
    target = next(d for d in listing(c)['mine'] if d['current'] and d['id'] != 'host')
    assert sign_out(c, target['id']+'/sign-out').status_code == 200
    assert remote_access.same_browser_session(cfg, replacement, 'owner') is None
    try:
        refused = claim()
    except Exception as exc:
        from sqlalchemy.exc import OperationalError
        assert isinstance(exc, OperationalError) and 'no such table: system_schedule_attempts' in str(exc.orig)
    else:
        assert refused.status_code >= 400
    manifest = native.put(base+'manifest', headers=headers, json=heart_manifest(['steps']))
    assert manifest.status_code == 200
    ack = native.put(base+'health/days', headers=headers, json=upload_payload(seq=21,day='2026-11-18',names=('steps',)))
    assert ack.status_code == 200 and ack.get_json()['accepted_seq'] == 21
    event(home,role,'ack21',ack=ack.get_json())
    from core import web_push
    from core.handlers import mobile_health
    from storage import remote_access_authorization_service as authorizations, web_push_service
    who = {'id':'inst_123','owner':'owner@test.invalid','owner_subject':'owner'}
    request = store.show_request(phone['request'])
    authorizations.upsert_scoped(reference=None, instance_id='inst_123', subject='owner', email=who['owner'],
        scope_kind='instance', scope_ref='inst_123', authorization_state='current', last_checked_at=1,
        updated_at=1, claims={'vibe_instance_id':'inst_123','vibe_instance_role':'owner',
                              'vibe_instance_access_source':'owner'})
    with get_cached_sqlite_engine().begin() as reg:
        web_push_service.upsert_subscription(reg, user_key='remote:owner', device_id='fixture-alert',
            payload={'endpoint':'https://avibe.bot/api/push/apns/' + 'a'*43,
                     'keys':{'p256dh':'synthetic','auth':'synthetic'}})
    alerts = []
    def inert_sink(*, payload, **_):
        reader.execute('BEGIN')
        assert reader.execute(read).fetchone() == (21,)
        checkpoint('private')  # released budget committed; no external send
        assert reader.execute(read).fetchone() == (21,)  # previously admitted WAL snapshot only
        reader.commit()
        alerts.append(payload)
    web_push.send_web_push = inert_sink
    mobile_health.notify_phone(store, request, who, caller='fixture')
    alert, = alerts
    assert alert['operation'] == request['operation'] and alert['url'] == '/mobile/health/'+request['id']
    mobile_health.publish_request_card(request, 'fixture')  # already-admitted CLI, no new Agent turn
    native.get(alert['url'])  # a navigation only, no browser, no JS or network
    with get_cached_sqlite_engine().connect() as reg:
        card = reg.exec_driver_sql('SELECT type FROM messages WHERE native_message_id=?',
                                   ('mobile:'+request['id']+':created',)).one()
        from storage.messages_service import NOTIFY_TYPE, INPUT_TURN_AUTHOR_TYPES
        assert card[0] == NOTIFY_TYPE and ('harness', card[0]) not in INPUT_TURN_AUTHOR_TYPES
        assert reg.exec_driver_sql('SELECT count(*) FROM agent_runs').scalar_one() == 0
    # Ordinary unreopened handles cannot bind new work after the cut.
    from core.mobile_health_contract import MobileError
    event(home,role,'before-existing-only',in_transaction=reader.in_transaction)
    try:
        mobile_store.MobileStore(existing_only=True)
    except Exception as exc:
        event(home,role,'first-existing-only',**error(exc))
        checkpoint('listener-terminal')
        event(home,role,'original-reader-after-independent-probes',image=image(reader))
        reader.rollback()
        if not isinstance(exc, MobileError):
            raise
        assert exc.code == 'contract_unsupported'
    else:
        raise AssertionError('released constructor accepted sealed format')
    for use, table in [(lambda: reader.execute(read).fetchone(), 'devices'),
                       (lambda: store.revoke(device_id='fixture-no-such-device'), 'devices'),
                       (lambda: store.show_request(phone['request']), 'requests'),
                       (lambda: store.take_push_budget('fixture-alert'), 'push_attempts')]:
        try:
            use()
        except sqlite3.OperationalError as exc:
            assert 'no such table: '+table in str(exc)
        else:
            raise AssertionError('released statement bound to sealed names')
    reader.close()


if __name__ == '__main__':
    main(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), sys.argv[3])
