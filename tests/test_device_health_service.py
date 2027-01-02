"""One owner's real consent, released private data and channel command retirement."""
from datetime import datetime, timezone
import pytest
from sqlalchemy import select

from core.handlers import devices, device_schedule as schedule
from core.mobile_health_contract import MobileError
from storage import device_health_retirement as retire, device_channel_registry as links
from storage.db import get_cached_sqlite_engine
from config.v2_config import V2Config
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.test_device_health_consent import phones  # noqa: F401
from tests.test_device_health_cleanup import install  # noqa: F401
from vibe.authorization import instance_owner_context


def invocation():
    return devices.invocation()


def test_never_paired_instance_does_not_advertise_history_or_return_days(fresh_paired_home, monkeypatch):
    from tests.fixtures.device_serving_origin import serving_paired_origin
    from tests.test_instance_device_registry import listing
    from vibe import ui_server

    config = V2Config.default()
    assert not config.remote_access.vibe_cloud.is_runtime_paired()
    config.save()
    with serving_paired_origin(monkeypatch, config):
        page = listing(ui_server.app.test_client(), 'http://127.0.0.1:5123')
        assert page['device_storage']['state'] == 'ready'
        assert page['health_history'] is False
        with pytest.raises(MobileError, match='instance_not_eligible') as refused:
            devices.health_read(invocation(), ['steps'], period='today')
        assert refused.value.status == 403


def values(store):
    with store.transaction(read_only=True) as db:
        return [tuple(r) for r in db.execute('SELECT device_id,day,item FROM health_days ORDER BY device_id,day')]


def connect(phone, ctx, names):
    req = devices.create_request(ctx,'health.connect',{},device=phone.device)['request']
    assert devices.show_request(ctx,req['id'])['request']['id'] == req['id']
    claim = phone.claim(req['id'])
    g = phone.consume(claim,names,phone.approve(claim,names))
    phone.upload(g,1,names)
    return g


@pytest.mark.parametrize('action',['targeted-disconnect','unbound-clear'])
def test_existing_legacy_root_is_managed_offline_without_installing_a_queue(monkeypatch, action, tagged_device_seed, prepare_moved_device):
    from contextlib import closing
    import sqlite3
    from config.v2_config import V2Config
    from vibe import permissions

    seed = tagged_device_seed('pair') / 'state'
    with closing(sqlite3.connect((seed/'mobile/mobile.sqlite3').as_uri()+'?mode=ro', uri=True)) as db:
        before = db.execute('SELECT device_id,day,item FROM health_days ORDER BY device_id,day').fetchall()
    assert before
    with closing(sqlite3.connect((seed/'vibe.sqlite').as_uri()+'?mode=ro', uri=True)) as db:
        (target,), = db.execute('SELECT device_id FROM device_health_links WHERE mobile_id=?', (before[0][0],)).fetchall()
    source = prepare_moved_device('pair')
    store = source.mobile_store()
    assert values(store) == before
    install = V2Config.load()
    monkeypatch.setattr(permissions,'get_current_permissions',lambda *_: pytest.fail('network during local withdrawal'))
    if action == 'unbound-clear':
        install.remote_access.vibe_cloud.instance_id = None
        install.save()
        assert devices.erase_health(invocation()) == {'purged':True}
        assert not values(store)
    else:
        assert devices.disconnect_health(invocation(),device='another-installation') == {'disconnected':False,'reason':'not_source'}
        assert store.active_device()
        assert devices.disconnect_health(invocation(),device=target) == {'disconnected':True}
        assert values(store) == before
    assert not store.active_device()
    with store.transaction(read_only=True) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'channel_*'").fetchone()


@pytest.mark.parametrize('loss',['before-intent','after-intent','unreadable'])
def test_unavailable_registered_root_is_not_empty_and_cannot_be_replaced(phones,loss):
    store, add = phones
    connect(add('owner','lost-file').enroll(),invocation(),['steps'])
    path = store.path
    held = path.with_suffix('.fixture-held')
    with retire.writer() as reg:
        if loss == 'before-intent':
            path.rename(held)
        frozen = retire.begin_erase(reg,caller='local',source=store.source)
    if loss != 'before-intent':
        path.rename(held)
    if loss == 'unreadable':
        path.write_bytes(b'not a database')
    try:
        with pytest.raises(MobileError,match='private_storage_unavailable'):
            retire.finish_erase(frozen, open_source=invocation().open_source)
        with get_cached_sqlite_engine().connect() as reg:
            assert retire.pending(reg) == frozen
        if loss == 'unreadable':
            assert path.read_bytes() == b'not a database'
        else:
            assert not path.exists()
    finally:
        held.replace(path)
    assert values(store)
    retire.finish_erase(frozen, open_source=invocation().open_source)
    assert not values(store)


def test_pending_clear_checks_the_private_writer_it_uses(phones, monkeypatch):
    from storage import device_cutover as cut
    from storage.mobile_store import MobileStore

    store, add = phones
    connect(add('owner', 'clear').enroll(), invocation(), ['steps'])
    assert values(store)
    with retire.writer() as reg:
        intent = retire.begin_erase(reg, caller='local', source=store.source)
    checked, erased = [], []
    check, revoke = cut._check_private, MobileStore.revoke_locked
    def witness(db, generation):
        check(db, generation)
        if generation == store.source.cut and db.in_transaction:
            checked.append(db)
    def erase(self, db, **kwargs):
        assert db.in_transaction and any(conn is db for conn in checked)
        erased.append(db)
        return revoke(self, db, **kwargs)
    monkeypatch.setattr(cut, '_check_private', witness)
    monkeypatch.setattr(MobileStore, 'revoke_locked', erase)
    retire.finish_erase(intent, open_source=invocation().open_source)
    assert len(erased) == 1 and not values(store)


def test_withdrawal_identifies_a_restored_file_before_opening_it_for_write(phones):
    import json
    store, add = phones
    connect(add('owner', 'missing-at-withdrawal').enroll(), invocation(), ['steps'])
    days = values(store)
    assert days
    path = store.path
    held = path.with_suffix('.fixture-held')
    path.rename(held)
    try:
        with pytest.raises(MobileError, match='private_storage_unavailable'):
            devices.disconnect_health(invocation())
        with get_cached_sqlite_engine().connect() as reg:
            obligation = retire.pending_withdrawal(reg)
            assert obligation
            frozen = json.loads(obligation)
            assert frozen['cut'] == store.source.cut and frozen['queue']
            assert frozen['file'] == store.source.cut
        path.touch()  # The registered path exists again, but this is not its queue.
        with pytest.raises(MobileError, match='private_storage_unavailable'):
            retire.finish_withdrawal(obligation, open_source=invocation().open_source)
        assert path.read_bytes() == b''
        with get_cached_sqlite_engine().connect() as reg:
            assert retire.pending_withdrawal(reg) == obligation
    finally:
        held.replace(path)
    retire.finish_withdrawal(obligation, open_source=invocation().open_source)
    assert not store.active_device() and values(store) == days


@pytest.mark.parametrize('operation', ['health.connect', 'health.refresh'])
def test_remote_request_creation_keeps_the_installation_admitted_before_observation(phones, install, monkeypatch, operation):
    store, add = phones
    phone = add('owner', 'request-scope').enroll()
    connect(phone, invocation(), ['steps'])
    observe = devices._live_observation
    observations = []
    def after_repair():
        install.remote_access.vibe_cloud.instance_id = 'inst_successor'
        install.save()
        result = observe()
        observations.append(result[0].instance)
        return result
    ctx = schedule.Invocation(None, phone.ctx)
    with store.transaction(read_only=True) as db:
        before = list(db.execute('SELECT id FROM channel_requests ORDER BY id'))
    monkeypatch.setattr(devices, '_live_observation', after_repair)
    with pytest.raises(MobileError, match='health_sign_in_required'):
        devices.create_request(ctx, operation, {} if operation == 'health.connect' else {'metrics':['steps']})
    assert observations == ['inst_successor']
    with store.transaction(read_only=True) as db:
        assert list(db.execute('SELECT id FROM channel_requests ORDER BY id')) == before


def test_commands_admit_one_source_until_offline_withdrawal(phones):
    store, add = phones
    ctx = invocation()
    phone = add('owner','service-phone').enroll()
    assert not devices.health_status(ctx)['connected']
    grant = connect(phone,ctx,['steps'])
    assert devices.health_status(ctx)['device']['id'] == phone.device
    result = devices.health_read(ctx,['steps'],period='today')
    assert result['metrics']['steps']['items'][0]['availability'] == 'empty'
    previous = values(store)
    assert previous
    assert devices.disconnect_health(ctx,device='another-phone')['reason'] == 'not_source'
    refresh = devices.create_request(ctx,'health.refresh',{'metrics':['steps']})['request']
    assert devices.cancel_request(ctx,refresh['id'])['request']['state'] == 'canceled'
    assert devices.disconnect_health(ctx)['disconnected']
    assert values(store) == previous and not devices.health_status(ctx)['connected']
    with pytest.raises(MobileError, match='grant_retired'):
        phone.upload(grant,2,['steps'])
    assert values(store) == previous


@pytest.mark.parametrize('via', ['disconnect','settings'])
def test_a_displayed_offer_does_not_block_the_first_connect_after_health_off(phones,via):
    from storage import device_catalog
    import time
    store,add = phones
    phone,ctx = add('owner','displayed-connect').enroll(),invocation()
    previous = []
    if via == 'settings':
        connect(phone,ctx,['steps'])
        previous = values(store)
    rid = devices.create_request(ctx,'health.connect',{},device=phone.device)['request']['id']
    shown = phone.claim(rid)
    approval = phone.approve(shown,['sleep'])
    if via == 'settings':
        with retire.writer() as reg:
            device_catalog.change(reg,phone.viewer,phone.ctx.instance_id,'owner@test.invalid',phone.device,
                'health',False,int(time.time()),source=invocation().open_source(reg), health_identity={'id':phone.ctx.instance_id,'owner':'owner@test.invalid','owner_subject':'owner'})
            obligation = retire.pending_withdrawal(reg)
        assert obligation is not None
        retire.finish_withdrawal(obligation, open_source=invocation().open_source)  # Settings acknowledges only after its registry writer committed
    else:
        devices.disconnect_health(ctx)
    assert values(store) == previous
    assert devices.show_request(ctx,rid)['request']['state'] == 'canceled'
    with pytest.raises(MobileError):
        phone.consume(shown,['sleep'],approval)
    new = devices.create_request(ctx,'health.connect',{},device=phone.device)['request']['id']
    assert new != rid and phone.claim()['id'] == new


@pytest.mark.parametrize('damage', ['descriptor', 'epoch', 'revision', 'text'])
def test_credential_end_keeps_its_fence_with_an_unreadable_source(phones, damage):
    import json
    import time
    from storage import device_health_source as sources, device_registry
    from storage.models import state_meta
    store, add = phones
    phone = add('owner','damaged-source').enroll()
    connect(phone,invocation(),['steps'])
    before = values(store)
    assert before
    _, code = phone.admission(rotate=True)
    now = int(time.time())
    with retire.writer() as reg:
        assert links.known_code(reg,code,now)['digest']
        if damage == 'epoch':
            assert reg.exec_driver_sql("UPDATE device_channel_links SET epoch=CAST(x'ff' AS TEXT) "
                                       "WHERE device_id=? AND grant_id IS NOT NULL", (phone.device,)).rowcount == 1
        else:
            where = state_meta.c.key.startswith(sources.SLOT_PREFIX)
            raw = 'not a descriptor'
            if damage in ('revision', 'text'):
                slot, = reg.scalars(select(state_meta.c.value_json).where(where))
                slot = json.loads(slot)
                slot['grant'].update({'revision': 1 << 63} if damage == 'revision' else {'account': '\ud800'})
                raw = json.dumps(slot)
            assert reg.execute(state_meta.update().where(where).values(value_json=raw)).rowcount == 1
    device_registry.sign_out(phone.viewer[0],'owner',owner=True,caller=None,device_id=phone.device,
                             now=now,lifetime=3600)
    with get_cached_sqlite_engine().connect() as reg:
        row = reg.execute(select(links.links.c.revoked_at,links.links.c.credential_hash,links.links.c.grant_id)
                          .where(links.links.c.device_id == phone.device)).one()
        assert row.revoked_at is not None and row.credential_hash is None and row.grant_id is None
        with pytest.raises(MobileError, match='link_revoked'):
            links.known_device(reg,phone.token,now)
        with pytest.raises(MobileError, match='device_unauthorized'):
            links.known_code(reg,code,now)
        assert not retire.cleanup_due(reg)
    assert values(store) == before
    if damage in ('revision', 'text'):
        with pytest.raises(ValueError):
            sources.published_grant(slot)


@pytest.mark.parametrize('fault', ['parameter', 'database'])
def test_cleanup_lookup_distinguishes_bind_failure_from_database_failure(phones, fault):
    import time
    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError
    from storage import device_registry
    store, add = phones
    phone = add('owner', 'lookup-fault').enroll()
    grant = connect(phone, invocation(), ['steps'])
    days = values(store)
    assert days
    _, code = phone.admission(rotate=True)
    now = int(time.time())
    engine = get_cached_sqlite_engine()
    hits = []
    def fault_lookup(_conn, _cursor, sql, params, _context, _many):
        if sql.lstrip().upper().startswith('SELECT') and grant in params:
            hits.append(True)
            if fault == 'parameter':
                return sql, tuple(object() if arg == grant else arg for arg in params)
            return 'SELECT id FROM missing_fixture_table', ()
        return sql, params
    from sqlalchemy import Engine

    event.listen(Engine, 'before_cursor_execute', fault_lookup, retval=True)
    try:
        def sign_out():
            device_registry.sign_out(phone.viewer[0], 'owner', owner=True, caller=None, device_id=phone.device,
                                     now=now, lifetime=3600)
        if fault == 'database':
            with pytest.raises(OperationalError, match='no such table'):
                sign_out()
        else:
            sign_out()
    finally:
        event.remove(Engine, 'before_cursor_execute', fault_lookup)
    assert hits == [True]
    with engine.connect() as reg:
        if fault == 'database':  # Sign-out was not acknowledged; the whole writer rolled back.
            assert links.known_device(reg, phone.token, now)['grant_id'] == grant
            assert links.known_code(reg, code, now)['digest']
        else:
            with pytest.raises(MobileError, match='link_revoked'):
                links.known_device(reg, phone.token, now)
            with pytest.raises(MobileError, match='device_unauthorized'):
                links.known_code(reg, code, now)
        assert not retire.cleanup_due(reg)
    assert values(store) == days


def test_settings_can_withdraw_before_private_activation(phones):
    import time
    from storage import device_catalog
    store, add = phones
    phone = add('owner', 'published-only').enroll()
    shown, _, gid = phone.setup(['steps'])
    assert not store.active_device()
    identity = dict(id=phone.ctx.instance_id, owner='owner@test.invalid', owner_subject='owner')
    with retire.writer() as reg:
        result = device_catalog.change(reg, phone.viewer, identity['id'], identity['owner'], phone.device,
                                       'health', False, int(time.time()), health_identity=identity, source=invocation().open_source(reg))
        obligation = retire.pending_withdrawal(reg)
    assert result['function']['on'] is False and obligation
    retire.finish_withdrawal(obligation, open_source=invocation().open_source)
    assert not store.active_device()
    assert devices.show_request(invocation(), shown['id'])['request']['state'] == 'canceled'
    with pytest.raises(MobileError, match='grant_retired'):
        phone.upload(gid, 1, ['steps'])


def test_withdrawal_commit_cut_preserves_days_and_recovers_prior_offers(phones, monkeypatch):
    from core.handlers import device_schedule_recovery as recovery
    store, add = phones
    ctx = invocation()
    p = add('owner', 'withdraw-cut').enroll()
    connect(p, ctx, ['steps'])
    days = values(store)
    assert days
    offer = p.claim(p.enqueue())
    frozen = []
    def interrupted(intent, **options):
        frozen.append(intent)
        raise OSError('withdraw-cut')
    with monkeypatch.context() as m:
        m.setattr(retire, 'finish_withdrawal', interrupted)
        with pytest.raises(MobileError, match='private_storage_unavailable'):
            devices.disconnect_health(ctx)
    assert store.active_device() and values(store) == days  # outer commit did not mutate the private file
    with get_cached_sqlite_engine().connect() as reg:
        assert retire.pending_withdrawal(reg) == frozen[0] and frozen[0]
        assert reg.scalar(select(links.links.c.grant_id).where(links.links.c.epoch == p.epoch)) is None
    recovery.recover_paired(None)
    assert devices.show_request(ctx,offer['id'])['request']['state'] == 'canceled'
    assert not store.active_device() and values(store) == days
    connect(p,ctx,['steps'])
    successor = store.active_device()['id']
    retire.finish_withdrawal(frozen[0], open_source=invocation().open_source)
    assert store.active_device()['id'] == successor and set(days) <= set(values(store))


@pytest.mark.parametrize('cached', [False, True], ids=['live', 'cached'])
def test_relative_read_and_audit_follow_reported_phone_zone(phones, monkeypatch, cached):
    from storage import mobile_store, mobile_read_proof as proof
    from tests.test_mobile_health_read_proof import offline
    from vibe import runtime
    store, add = phones
    phone = add('owner', 'travelling').enroll()
    connect(phone, invocation(), ['steps'])
    devices.report_manifest(phone.token, dict(contract=1,app_version='1',os_version='1',timezone='America/Los_Angeles',
                                             capabilities={'health':'available'}), open_source=invocation().open_source)
    # Use a sample from the enrollment's own day: 01:00 UTC is the previous civil date in LA.
    instant = datetime.now(timezone.utc).replace(hour=1,minute=0,second=0,microsecond=0)
    from datetime import timedelta
    expected = (instant.date() - timedelta(days=1)).isoformat()
    runtime.acquire_service_instance_lock()
    try:
        if cached:
            assert proof.refresh_service_proof(store) and proof._slot()['health']
        with monkeypatch.context() as m:
            calls = offline(m) if cached else None
            m.setattr(mobile_store, '_now', lambda: instant.isoformat())
            result = devices.health_read(invocation(), ['steps'], period='today')
            assert result['metrics']['steps']['items'][0]['day'] == expected
            assert not calls
        with store.transaction(read_only=True) as db:
            assert tuple(db.execute("SELECT from_day,to_day FROM accesses WHERE operation='health.read' ORDER BY id DESC LIMIT 1").fetchone()) == (expected, expected)
    finally:
        runtime.release_service_instance_lock()


def test_current_service_endorsement_and_live_fallback(phones,monkeypatch):
    from storage import mobile_read_proof as proof
    from tests.test_mobile_health_read_proof import offline
    from vibe import runtime
    store,add = phones
    phone,ctx = add('owner','read-proof').enroll(),invocation()
    connect(phone,ctx,['steps'])
    before = values(store)
    runtime.acquire_service_instance_lock()
    try:
        assert proof.refresh_service_proof(store)
        record = proof._slot()
        assert record['health']['channel_grant'][1:3] == [phone.device,phone.epoch]
        with monkeypatch.context() as m:
            calls = offline(m)
            assert devices.health_status(ctx)['device']['id'] == phone.device
            assert devices.health_read(ctx,['steps'],period='today')['metrics']['steps']['items']
            assert not calls
        assert proof.refresh_service_proof(periodic=True)
        assert proof._slot()['health'] is None
        with monkeypatch.context() as m:
            calls = offline(m)
            result = devices.health_status(ctx)
            assert not calls and result['read_allowed'] and result['device']['id'] == phone.device
            # Status is not a data read: losing the endorsement still forces
            # an actual read back to the issuer, where an outage fails closed.
            with pytest.raises(MobileError, match='instance_eligibility_unavailable'):
                devices.health_read(ctx, ['steps'], period='today')
            assert calls
        assert values(store) == before
    finally:
        runtime.release_service_instance_lock()


@pytest.fixture
def started_phones(fresh_paired_home, install, monkeypatch):
    """Signed installations; create the paired queue only through the first actual request."""
    from tests.test_device_health_cleanup import pair_health_install
    pair_health_install(install, monkeypatch)
    return signed_phones(install)


def signed_phones(install):
    """Sign in and enroll on an already bound instance without changing its credentials."""
    from types import SimpleNamespace
    from tests.test_instance_device_registry import client, login
    from tests.test_device_health_consent import Phone
    from vibe import remote_access
    from vibe.authorization import AuthorizationContext
    ctx = devices.invocation()
    manifest = dict(contract=1, app_version='1', os_version='1', timezone='UTC', capabilities={'health':'available'})
    def add(name):
        cookie = login(install, 'owner', 'owner', installation=name)
        sid = remote_access.parse_session_identity(install, cookie)['browser_session_id']
        with get_cached_sqlite_engine().connect() as reg:
            row = reg.execute(select(links.sessions).where(links.sessions.c.session_id == sid)).mappings().one()
        authority = AuthorizationContext(is_remote=True, subject='owner', instance_id=install.remote_access.vibe_cloud.instance_id,
                                         instance_role='owner', instance_kind='personal', instance_access_source='owner')
        p = Phone((row['binding'], 'owner', True, sid), row['device_id'], authority, paired=True)
        import base64, hashlib, secrets
        p.token = secrets.token_urlsafe(32)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(p.token.encode()).digest()).decode().rstrip('=')
        code = devices.issue_link(p.viewer, authority.instance_id, {'challenge':challenge}, open_source=ctx.open_source)['code']
        p.epoch = devices.redeem_link({'code':code,'credential':p.token}, None, open_source=ctx.open_source)['link_epoch']
        devices.report_manifest(p.token, manifest, open_source=ctx.open_source)
        return p, client(cookie)
    return SimpleNamespace(ctx=ctx, add=add, manifest=manifest)


@pytest.mark.parametrize('local', [False, True], ids=['signed', 'loopback'])
def test_three_a18_reads_make_no_issuer_requests_on_started_pair(started_phones, monkeypatch, local):
    from tests.test_device_health_catalog_parity import assert_route_calls
    from tests.test_device_health_clear import grant_rows, issuer_calls
    from tests.test_instance_device_registry import ORIGIN
    from vibe import ui_server
    from vibe.authorization import invocation_authority

    env = started_phones
    phone, signed = env.add('issuer-count-phone')
    connect(phone, env.ctx, ['steps'])
    authority = env.ctx.authority if local else phone.ctx
    actor, origin = (ui_server.app.test_client(), 'http://127.0.0.1:5123') if local else (signed, ORIGIN)
    grants, asked = grant_rows(), issuer_calls(monkeypatch)
    for path in ('/api/devices', '/api/devices/activity'):
        asked.clear()
        result = actor.get(path, base_url=origin)
        assert result.status_code == 200, result.text
        assert_route_calls('GET ' + path, local, asked)
        assert grant_rows() == grants
    asked.clear()
    with invocation_authority(authority):
        result = devices.health_status(devices.invocation())
    assert result['read_allowed'] and result['device']['id'] == phone.device
    assert_route_calls('Health status', local, asked)
    assert grant_rows() == grants


@pytest.mark.parametrize('closer', ['native', 'service', 'read'])
def test_endorsement_pins_the_producer_even_with_a_different_valid_witness(started_phones, monkeypatch, closer):
    from storage import mobile_read_proof as proof
    from storage import device_link_read_proof as links_proof
    from tests.fixtures.device_serving_origin import serving_paired_origin
    from tests.test_device_health_clear import issuer_calls, grant_rows
    from tests.test_instance_device_registry import listing
    from core.handlers import device_schedule_recovery as recovery
    env = started_phones
    ctx = env.ctx
    witness, _ = env.add('schedule-witness')
    def endorse():
        return links_proof.coordinated_refresh(None, periodic=False, open_source=ctx.open_source)
    with serving_paired_origin(monkeypatch, V2Config.load()):
        assert proof.prepare_schedule_proof()
        producer, browser = env.add('health-producer')
        first = connect(producer,ctx,['steps'])
        assert endorse()
        record = proof._slot()
        assert record['witness'] == [witness.device,witness.epoch]
        assert record['health']['channel_grant'] == ['owner',producer.device,producer.epoch,first,1]
        def private_state():
            from contextlib import closing
            from storage import device_health_source as sources
            import time
            with devices._preflight_read() as reg:
                scope = devices._scope(V2Config.load())
                grant = sources.current(reg, retire.observed_owner(reg, scope), time.time()).grant
                with closing(ctx.open_source(reg).mobile_store().open_reader(5)) as db:
                    identity, applied = db.execute('SELECT identity,applied FROM channel_health_proposals WHERE id=?', (grant.id,)).fetchone()
                    assert identity == grant.identity
                    return grant.id, grant.revision, grant.identity, applied
        def listed():
            page = listing(browser)
            assert page['device_storage']['state'] == 'ready'
            row, = [r for r in page['mine'] if r['id'] == producer.device]
            return next(f for f in row['functions'] if f['kind'] == 'health')
        assert proof.local_result(lambda store, admission: store.status(proof=admission), open_source=ctx.open_source)['connected']
        assert listed()['data'] == ['steps']
        _, _, second = producer.setup(['sleep'])
        before = private_state()
        assert second != first and before[:2] == (second, 2) and before[-1] == 0
        assert proof.local_result(lambda *_: pytest.fail('retired grant endorsed the new revision'), open_source=ctx.open_source) is None
        assert endorse() and proof._slot()['health'] is None
        diagnostic = {'code':'health_approved_waiting_for_phone'}
        asked, grants = issuer_calls(monkeypatch), grant_rows()
        waiting = devices.health_status(ctx)
        assert waiting.pop('person')['self']
        assert waiting == {'read_allowed':False, 'sync_state':'unknown', 'diagnostic':diagnostic}
        feature = listed()
        assert feature['diagnostic'] == diagnostic and 'data' not in feature and 'syncedAt' not in feature
        assert private_state() == before and not asked and grant_rows() == grants
        if closer == 'native':
            devices.report_manifest(witness.token, env.manifest, open_source=ctx.open_source)
            assert private_state() == before
            assert devices.report_manifest(producer.token, env.manifest, open_source=ctx.open_source)['grant_id'] == second
        elif closer == 'service':
            recovery.recover_paired(None)
        else:
            result = devices.health_read(ctx, ['steps'], period='today')
            assert asked and result['metrics']['steps']['items']
        assert private_state() == (*before[:3], 1)
        asked.clear()
        status = devices.health_status(ctx)
        assert status['device']['id'] == producer.device and set(status['confirmed_metrics']) == {'steps','sleep'}
        assert set(listed()['data']) == {'steps','sleep'} and not asked
        assert endorse()
        assert proof._slot()['witness'] == [witness.device,witness.epoch]
        assert proof._slot()['health']['channel_grant'] == ['owner',producer.device,producer.epoch,second,2]


@pytest.mark.parametrize('damage', ['missing-receipt', 'changed-receipt', 'foreign-file'])
def test_status_requires_positive_pending_evidence(started_phones, monkeypatch, damage):
    from tests.test_device_health_clear import issuer_calls, grant_rows
    from tests.test_instance_device_registry import listing
    env = started_phones
    producer, browser = env.add('approved-phone')
    ctx = env.ctx
    asked = issuer_calls(monkeypatch)
    assert devices.health_status(ctx) == {'read_allowed':True, 'connected':False, 'metrics':{}}
    with devices._preflight_read() as reg:
        assert ctx.open_source(reg).existing_store() is None
    assert not asked
    connect(producer, ctx, ['steps'])
    _, _, pending = producer.setup(['sleep'])
    with devices._preflight_read() as reg:
        store = ctx.open_source(reg).mobile_store()
    if damage == 'foreign-file':
        store.path.rename(store.path.with_suffix('.held'))
        store.path.write_bytes(b'foreign file: preserve')
    else:
        with store.transaction() as db:
            statement = ('DELETE FROM channel_health_proposals' if damage == 'missing-receipt' else
                         "UPDATE channel_health_proposals SET metrics='[]'")
            assert db.execute(statement + ' WHERE id=?', (pending,)).rowcount == 1
    grants = grant_rows()
    asked.clear()
    status = devices.health_status(ctx)
    assert status == {'read_allowed':False, 'sync_state':'unknown', 'diagnostic':{'code':'private_storage_unavailable'}}
    row, = [r for r in listing(browser)['mine'] if r['id'] == producer.device]
    for feature in row['functions']:
        if feature['kind'] == 'health':
            assert not feature.get('data') and not feature.get('diagnostic')
    assert not asked and grant_rows() == grants
    if damage == 'foreign-file':
        assert store.path.read_bytes() == b'foreign file: preserve'


@pytest.mark.parametrize('end',['signout','idle','replacement'])
def test_enrollment_end_and_delayed_cleanup_preserve_daily_rows(phones,end):
    import time
    from storage import device_registry
    from core.handlers import device_schedule_recovery as recovery
    store,add = phones
    ctx = invocation()
    p = add('owner','retired').enroll()
    connect(p,ctx,['steps'])
    original = values(store)
    assert original
    if end == 'idle':
        with retire.writer() as reg:
            reg.execute(links.links.update().where(links.links.c.epoch == p.epoch).values(last_seen=int(time.time())-links.IDLE-1))
        recovery._maintain(None, open_source=invocation().open_source)
    elif end == 'signout':
        device_registry.sign_out(p.viewer[0],'owner',owner=True,caller=None,device_id=p.device,now=int(time.time()),lifetime=3600)
    else:
        successor = add('owner','approved-successor').enroll()
        connect(successor,ctx,['sleep'])
    assert set(original) <= set(values(store))
    if end != 'replacement':
        with get_cached_sqlite_engine().connect() as reg:
            assert retire.cleanup_due(reg)
    retire.finish_cleanup(open_source=invocation().open_source)
    with store.transaction(read_only=True) as db:
        assert db.execute('SELECT revoked_at FROM devices WHERE id=?',(original[0][0],)).fetchone()[0]
    assert set(original) <= set(values(store))
    if end == 'replacement':
        assert devices.health_status(ctx)['device']['id'] == successor.device


def test_first_channel_observation_after_same_owner_repair_keeps_history(phones,install):
    store,add = phones
    ctx = invocation()
    connect(add('owner','same-owner-repair').enroll(),ctx,['steps'])
    before = values(store)
    assert before
    install.remote_access.vibe_cloud.instance_id = 'inst_repaired'
    install.save()
    # Reading status cannot establish the first observation or retire a phone.
    assert devices.health_status(ctx) == {'read_allowed': False, 'sync_state':'unknown',
                                         'diagnostic': {'code':'instance_eligibility_unavailable'}}
    assert store.active_device() and values(store) == before
    with pytest.raises(MobileError, match='not_connected'):
        devices.health_read(ctx, ['steps'], period='today')
    assert devices.health_status(ctx) == {'read_allowed':True,'connected':False,'metrics':{}}
    assert not store.active_device() and values(store) == before
    with get_cached_sqlite_engine().connect() as reg:
        assert not reg.execute(select(links.links.c.grant_id).where(links.links.c.grant_id.is_not(None))).first()


@pytest.mark.parametrize('evidence', ['same-owner', 'other-owner', 'cached', 'superseded', 'substituted', 'changed-secret', 'changed-issuer'])
def test_explicit_health_maintenance_requires_former_issuer_continuity(phones, install, monkeypatch, evidence):
    from types import SimpleNamespace
    from core.handlers.mobile_health import maintenance_pass
    from vibe import permissions, runtime

    store, add = phones
    phone = add('owner', 'repair-sweep').enroll()
    ctx = invocation()
    connect(phone, ctx, ['steps'])
    devices.health_read(ctx, ['steps'], period='today')
    def reads():
        with store.transaction(read_only=True) as db:
            return [tuple(r) for r in db.execute("SELECT * FROM accesses WHERE operation='health.read' ORDER BY id")]
    days, audits = values(store), reads()
    assert days and audits
    install.remote_access.vibe_cloud.instance_id = 'inst_repaired'
    if evidence == 'changed-secret':
        install.remote_access.vibe_cloud.instance_secret = 'fixture-successor-secret'
    if evidence == 'changed-issuer':
        install.remote_access.vibe_cloud.backend_url = 'https://another-fixture.invalid'
    install.save()
    # No data/status request, login, new consent or new-instance observation before the sweep.
    original = permissions._get_current_permissions
    def answer(config):
        with monkeypatch.context() as m:
            m.setattr(permissions, '_get_current_permissions', original)
            if evidence == 'superseded':
                devices._live_observation()
            reply = original(config)
        if evidence == 'other-owner':
            reply.projection['access']['owner']['user_id'] = 'another-owner'
        if evidence == 'cached':
            return SimpleNamespace(source='cache', projection=reply.projection)
        return reply
    monkeypatch.setattr(permissions, '_get_current_permissions', answer)
    path, held = store.path, store.path.with_suffix('.held')
    if evidence == 'substituted':
        path.rename(held)
        path.write_bytes(b'not the paired generation')
    runtime.acquire_service_instance_lock()
    try:
        if evidence == 'substituted':
            with pytest.raises(MobileError, match='private_storage_unavailable'):
                maintenance_pass(None, check_eligibility=True, open_source=ctx.open_source)
            assert path.read_bytes() == b'not the paired generation'
        else:
            maintenance_pass(None, check_eligibility=True, open_source=ctx.open_source)
    finally:
        runtime.release_service_instance_lock()
        if evidence == 'substituted':
            held.replace(path)
    assert bool(store.active_device()) == (evidence != 'same-owner')
    assert values(store) == days and reads() == audits


@pytest.mark.parametrize('changed_secret', [False, True], ids=['same-secret','rotated-secret'])
def test_repaired_instance_fresh_consent_does_not_reimport_former_days(request, monkeypatch, changed_secret):
    """A released day stays on disk, but belongs to its original instance ID."""
    from datetime import timedelta
    from tests.test_mobile_health import upload_payload
    from tests.test_permissions import _projection
    from vibe import permissions

    # This case checks a loopback read as well as the signed one. Emulate only
    # issuer transport; keep the real pairing-bound cache write on every live GET.
    get_permissions = permissions._get_current_permissions
    store, add = request.getfixturevalue('phones')
    install = request.getfixturevalue('install')
    def issuer(config, _reload, method, suffix):
        assert (method, suffix) == ('GET', '')
        projection = _projection(config.remote_access.vibe_cloud.instance_id)
        projection['access']['owner'].update(user_id='owner', email='owner@test.invalid')
        return projection, {}
    monkeypatch.setattr(permissions, '_backend_request', issuer)
    monkeypatch.setattr(permissions, '_get_current_permissions', get_permissions)
    old = add('owner', 'before-repair').enroll()
    ctx = invocation()
    gid = connect(old, ctx, ['steps'])
    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    with old.writer() as w:
        body = dict(upload_payload(seq=2, day=yesterday, names=['steps']), stream='recent', grant_id=gid)
        assert w.upload(old.token, body)['accepted_seq'] == 2
    def day():
        return devices.health_read(ctx, ['steps'], start=yesterday, end=yesterday)['metrics']['steps']['items'][0]
    assert day()['value'] == {'count': 987654321}
    prior = values(store)
    from storage.remote_access_authorization_service import reconcile_instance_binding
    previous = install.remote_access.vibe_cloud.instance_id
    install.remote_access.vibe_cloud.instance_id = 'inst_repaired'
    if changed_secret:
        install.remote_access.vibe_cloud.instance_secret = 'fixture-rotated-secret'
    install.save()
    assert reconcile_instance_binding(instance_id='inst_repaired', instance_kind='personal',
                                      previous_instance_id=previous)['ready']
    from tests.fixtures.device_serving_origin import serving_paired_origin
    with serving_paired_origin(monkeypatch, install):
        repaired, browser = signed_phones(install).add('after-repair')

        def check_routes(connected):
            from tests.test_instance_device_registry import ORIGIN
            from vibe import ui_server
            for reader, origin in ((browser, ORIGIN), (ui_server.app.test_client(), 'http://127.0.0.1:5123')):
                def get(path):
                    return reader.get('/api/devices' + path, base_url=origin)
                listed = get('')
                assert listed.status_code == 200, listed.text
                page = listed.get_json()
                assert page['device_storage']['state'] == 'ready'
                assert page['health_history'] is connected and not page['unlinked_health']
                activity = get('/activity')
                assert activity.status_code == 200, activity.text
                assert all(r.get('device_id') != old.device for r in activity.get_json()['items'] if r['kind'] == 'healthRead')
                detail = get(f'/{old.device}/health')
                assert (detail.status_code, detail.get_json()) == (404, {'error': 'device_not_found'})
                audit = get(f'/{old.device}/health/reads')
                assert audit.status_code == 200 and not audit.get_json()['items'], audit.text
                if connected:
                    current = get(f'/{repaired.device}/health')
                    assert current.status_code == 200 and current.get_json()['function']['data'] == ['steps'], current.text
        if changed_secret:
            with pytest.raises(MobileError, match='not_connected'):
                day()
            assert devices.health_status(ctx) == {'read_allowed':True,'connected':False,'metrics':{}}
            check_routes(False)
        connect(repaired, ctx, ['steps'])
        with store.transaction(read_only=True) as db:
            row = db.execute('SELECT revoked_at FROM devices WHERE instance_id=?', (previous,)).fetchone()
            assert row is not None and (row[0] is None) == changed_secret
        if changed_secret:
            check_routes(True)
        assert devices.health_status(ctx)['device']['id'] == repaired.device
        unseen = day()
        assert (unseen['day'], unseen['availability'], unseen['value']) == (yesterday, 'not_synced', None)
        assert set(prior) <= set(values(store))
        if changed_secret:
            with store.transaction(read_only=True) as db:
                assert db.execute('SELECT 1 FROM devices WHERE instance_id=? AND revoked_at IS NULL', (previous,)).fetchone()
                assert db.execute("SELECT 1 FROM accesses WHERE operation='health.read' AND from_day=?", (yesterday,)).fetchone()
            assert devices.erase_health(ctx) == {'purged':True}
            assert not values(store)
            with store.transaction(read_only=True) as db:
                assert not db.execute('SELECT 1 FROM devices WHERE revoked_at IS NULL').fetchone()


@pytest.mark.parametrize('prior',['adoptable','unactivated'])
def test_erase_fences_unspent_legacy_and_unactivated_channel_work(phones,prior):
    from core.handlers import device_health_transaction as tx
    from tests.test_device_health_publication import index, legacy_phone
    store,add = phones
    p = add('owner','fenced-before-use')
    if prior == 'adoptable':
        old,_ = legacy_phone(store,p)
        index(store)
        raw,code = p.admission()
        def retry():
            with tx.live_writer(open_source=invocation().open_source) as w:
                w.adopt(code,raw,old['credential'])
    else:
        p.enroll()
        sheet,approval,gid = p.setup(['steps'])
        with store.transaction(read_only=True) as db:
            assert db.execute('SELECT applied FROM channel_health_proposals WHERE id=?',(gid,)).fetchone()[0] == 0
        def retry():
            p.consume(sheet,['steps'],approval)
    with retire.writer() as reg:
        frozen = retire.begin_erase(reg,caller='local',source=store.source)
    with pytest.raises(MobileError):
        retry()
    retire.finish_erase(frozen, open_source=invocation().open_source)
    with pytest.raises(MobileError):
        retry()
    assert not store.active_device()
    assert not devices.health_status(invocation())['connected']


@pytest.mark.parametrize('case', ['older-observation', 'confirmed-transfer', 'expired-at-commit', 'fresh-at-commit', 'link-only', 'cached', 'absent', 'substituted'])
def test_only_an_ordered_live_owner_change_can_purge_days(phones, monkeypatch, case):
    from pathlib import Path
    from types import SimpleNamespace
    from vibe import permissions, runtime
    from storage import device_health_source as sources, mobile_read_proof as proof

    store,add = phones
    phone = add('owner','owner-observation').enroll()
    connect(phone,invocation(),['steps'])
    devices.health_read(invocation(), ['steps'])  # real former-owner read audit
    if case == 'confirmed-transfer':
        from storage import device_health_partition as partition
        import json
        member = add('member', 'other-observation').enroll()
        member.upload(member.setup(['steps'])[2], 1, ['steps'])
        with devices._preflight_read() as reg:
            old, = [json.loads(raw) for key, raw in sources.publications(reg) if key.startswith(sources.MEMBER_PREFIX)]
    before = values(store)
    baseline = {p.name: p.read_bytes() for p in store.source.baseline.iterdir() if p.is_file()}
    assert before and baseline
    def audits():
        with store.transaction(read_only=True) as db:
            return [tuple(r) for r in db.execute('SELECT operation,caller FROM accesses ORDER BY rowid')]
    old_audits = audits()
    assert any(op == 'health.read' for op, _ in old_audits)
    original = permissions._get_current_permissions
    def answer(config):
        with monkeypatch.context() as m:
            m.setattr(permissions,'_get_current_permissions',original)
            if case == 'older-observation':
                with devices._live_transaction():
                    pass  # a newer, affirmative observation of the original owner
            reply = original(config)
        reply.projection['access']['owner']['user_id'] = 'transferred-owner'
        if case == 'cached':
            return SimpleNamespace(source='cache', projection=reply.projection)
        return reply
    runtime.acquire_service_instance_lock()
    try:
        monkeypatch.setattr(permissions,'_get_current_permissions',answer)
        path = Path(store.path)
        held = path.with_name(path.name + '.held')
        if case in ('absent', 'substituted'):
            path.rename(held)
            if case == 'substituted':
                path.write_bytes(b'preserve foreign file')
        crossed = []
        if case in ('expired-at-commit', 'fresh-at-commit'):
            # Move the clock only after the private writer's real revoke, in
            # its uncommitted transaction. An entry-time check cannot pass this.
            elapsed = proof.suspend_elapsed
            original_revoke = type(store).revoke_locked
            def observed_revoke(self, db, *args, **kwargs):
                result = original_revoke(self, db, *args, **kwargs)
                assert db.in_transaction and not db.execute('SELECT 1 FROM health_days').fetchone()
                crossed.append(True)
                return result
            monkeypatch.setattr(type(store), 'revoke_locked', observed_revoke)
            monkeypatch.setattr(proof, 'suspend_elapsed', lambda: elapsed() + (181 if crossed and case == 'expired-at-commit' else 0))
        assert not proof.refresh_service_proof(None if case == 'link-only' else store, periodic=True)
        if case.endswith('-at-commit'):
            assert crossed == [True]
        if case in ('absent', 'substituted'):
            if case == 'substituted':
                assert path.read_bytes() == b'preserve foreign file'
                path.unlink()
            else:
                assert not path.exists()
            held.rename(path)
        if case in ('confirmed-transfer', 'fresh-at-commit'):
            assert values(store) == [] and not store.active_device()
            assert audits() == [('health.revoke', 'owner-transfer')]
            if case == 'confirmed-transfer':
                # A predecessor could leave its registry publication after
                # this same purge removed every proposal. It cannot veto the
                # new owner's first partition or revive the former phone.
                with retire.writer() as reg:
                    assert not list(sources.publications(reg))
                    reg.exec_driver_sql('DELETE FROM state_meta WHERE key=?', (partition.PARTITION,))
                    sources._set(reg, sources.grant_owner(sources.published_grant(old)), old, 1)
                partition.recover(invocation().open_source)
                with devices._preflight_read() as reg:
                    assert not partition.needed(reg, retire._queue_id(reg))
                    assert not any(k.startswith(sources.MEMBER_PREFIX) for k, _ in sources.publications(reg))
        else:
            assert values(store) == before and audits() == old_audits
            assert store.active_device()
        with get_cached_sqlite_engine().connect() as reg:
            assert sources.transfer_pending(reg) == (case in ('expired-at-commit', 'link-only', 'absent', 'substituted'))
        assert {p.name: p.read_bytes() for p in store.source.baseline.iterdir() if p.is_file()} == baseline
    finally:
        runtime.release_service_instance_lock()


@pytest.mark.parametrize('transport', ['accepted','already-at-limit','unknown','replaced-target'])
def test_connect_alert_uses_shared_budget_and_contains_only_routing(phones,monkeypatch,transport):
    import json
    import time
    from core import web_push
    from storage import device_push_registry as push, web_push_service
    store,add = phones
    p,ctx = add('owner','alert').enroll(),invocation()
    endpoint = 'https://avibe.bot/api/push/apns/'+'a'*43
    def subscription(auth):
        with get_cached_sqlite_engine().begin() as db:
            sub = web_push_service.upsert_subscription(db,user_key='remote:owner',device_id='install',
                payload={'endpoint':endpoint,'keys':{'p256dh':'fixture','auth':auth}})
            push.attest(db,sub,p.viewer[3],p.viewer[0],'owner',p.device,'owner@test.invalid','owner')
    subscription('fixture')
    with store.transaction() as db:
        count = 12 if transport == 'already-at-limit' else 11
        db.executemany('INSERT INTO channel_pushes(device_id,at) VALUES (?,?)',[(p.device,time.time())]*count)
    attempts, delivered = [], []
    def send(*, subscription, payload, admit_payload):
        attempts.append(True)
        assert payload is None
        if transport == 'replaced-target':
            replace('rotated')
        encoded, ttl = admit_payload()
        assert ttl > 0
        delivered.append(json.loads(encoded))
        if transport == 'unknown':
            raise OSError('unconfirmed')
    replace = subscription
    monkeypatch.setattr(web_push,'send_web_push',send)
    req = devices.create_request(ctx,'health.connect',{},device=p.device)['request']
    assert bool(req['notified']) == (transport == 'accepted')
    assert len(attempts) == int(transport != 'already-at-limit')
    if transport in {'accepted','unknown'}:
        alert, = delivered
        assert set(alert) == {'kind','operation','request_id','device_id','link_epoch','instance_id','expires_at','tag'}
        assert (alert['request_id'],alert['operation'],alert['device_id']) == (req['id'],'health.connect',p.device)
    else:
        assert not delivered
    # Retrying post-commit observation neither sends twice nor frees the slot.
    schedule._after_enqueue(ctx,req)
    assert len(attempts) == int(transport != 'already-at-limit')
    claim = p.claim(req['id'])
    gid = p.consume(claim,['steps'],p.approve(claim,['steps']))
    p.upload(gid,1,['steps'])
    with store.transaction() as db:
        assert db.execute('SELECT count(*) FROM channel_pushes').fetchone()[0] == 12
        db.execute('DELETE FROM channel_pushes')
    refresh = devices.create_request(ctx,'health.refresh',{'metrics':['steps']})['request']
    assert not refresh['notified'] and len(attempts) == int(transport != 'already-at-limit')
    with store.transaction(read_only=True) as db:
        assert not db.execute('SELECT 1 FROM channel_pushes').fetchone()


@pytest.mark.parametrize('action',['withdraw','erase'])
def test_disposition_belongs_to_the_queue_collector(phones,action):
    import time
    from storage import device_request_store as queue
    from core.handlers.device_health_transaction import live_writer
    store,add = phones
    p = add('owner','mixed-collection').enroll()
    ctx = invocation()
    connect(p, ctx, ['steps'])
    no_callback = devices.create_request(ctx,'health.refresh',{'metrics':['steps']})['request']['id']
    independent = p.enqueue(session='another-session')
    with live_writer(open_source=invocation().open_source) as w:
        target = w.prepare_claim_target(p.token)
        from core import device_channel_contract as wire
        args = wire.schedule_args({'title':'Keep','at':datetime.fromtimestamp(w.now+3600,timezone.utc).isoformat()},'UTC')
        regular,_ = queue.create(w.private,target,'alarm.create',args,None,w.now)
        schedule_id = regular['id']
        callback = queue.lookup(w.private,p.epoch,independent)['callback_run']
    (devices.erase_health if action == 'erase' else devices.disconnect_health)(ctx)
    with store.transaction() as private:
        if action == 'erase':
            assert queue.find_request(private,no_callback) is None
            assert queue.find_request(private,independent) is None
            assert queue.lookup(private,p.epoch,schedule_id)['state'] == regular['state']
            return
        disposed = queue.lookup(private,p.epoch,no_callback)
        owed = queue.lookup(private,p.epoch,independent)
        assert (disposed['state'],disposed['reason'],disposed['continuation']) == ('canceled','withdrawn','none')
        assert disposed['collect_at'] is not None
        assert (owed['state'],owed['continuation'],owed['callback_run'],owed['collect_at']) == ('canceled','pending',callback,None)
        queue.collect(private,time.time()+8*86400)
        assert queue.find_request(private,no_callback) is None
        assert queue.lookup(private,p.epoch,independent)['callback_run'] == callback
        assert queue.lookup(private,p.epoch,schedule_id)['state'] == regular['state']


@pytest.mark.parametrize('cut', ['before_private_commit', 'after_private_commit'])
def test_recovery_retries_one_erase_and_preserves_audits(phones, monkeypatch, cut):
    from storage.mobile_store import MobileStore
    from storage import mobile_read_proof as proof
    from vibe import runtime

    store, add = phones
    ctx = invocation()
    phone = add('owner','cut').enroll()
    grant = connect(phone,ctx,['steps'])
    days = values(store)
    assert days
    runtime.acquire_service_instance_lock()
    try:
        assert proof.refresh_service_proof(store)
        devices.health_read(ctx,['steps'],period='today')
        with store.transaction(read_only=True) as db:
            prior = [tuple(r) for r in db.execute('SELECT * FROM accesses ORDER BY id')]
        with retire.writer() as reg:
            intent = retire.begin_erase(reg,caller='cut',source=store.source)
        assert proof.local_result(lambda *_: pytest.fail('cached result during erase')) is None
        with monkeypatch.context() as m:
            obj, method = (MobileStore, 'revoke_locked') if cut == 'before_private_commit' else (retire, '_purge')
            original = getattr(obj,method)
            def interrupted(*args, **kwargs):
                original(*args, **kwargs)
                raise OSError('interrupted')
            m.setattr(obj, method, interrupted)
            with pytest.raises(OSError,match='interrupted'):
                retire.finish_erase(intent, open_source=invocation().open_source)
        assert values(store) == (days if cut == 'before_private_commit' else [])
        with get_cached_sqlite_engine().connect() as reg:
            assert retire.pending(reg) == intent
        with pytest.raises(MobileError):
            phone.upload(grant,2,['steps'])
        retire.finish_erase(intent, open_source=invocation().open_source)
        with store.transaction(read_only=True) as db:
            after = [tuple(r) for r in db.execute('SELECT * FROM accesses ORDER BY id')]
            assert after[:-1] == prior
            assert tuple(db.execute('SELECT caller,operation FROM accesses WHERE id=?',(after[-1][0],)).fetchone()) == ('cut','health.revoke')
            for table in ('health_days','metric_sync','health_history','health_history_gaps','channel_health_proposals',
                          'channel_health_attempts','channel_health_recent'):
                assert not db.execute('SELECT 1 FROM '+table).fetchone()
        with get_cached_sqlite_engine().connect() as reg:
            assert retire.pending(reg) is None
    finally:
        runtime.release_service_instance_lock()


def _asks(person, role='member'):
    """A partner's command for somebody who came in from afar, as the host records him."""
    from dataclasses import replace
    return schedule.Invocation(None, replace(person.ctx, instance_role=role, instance_access_source='email'),
                               open_source=invocation().open_source)


def test_a_viewer_cannot_connect_and_stops_or_clears_nobody_elses(phones):
    store, add = phones
    his = add('owner','his-phone').enroll()
    grant = connect(his,invocation(),['steps'])
    other = add('member','other-phone').enroll()
    asked = _asks(other, 'viewer')
    open_before = other.claim(other.enqueue())  # he was a member when it began
    before = values(store)
    for command in [
            lambda: devices.create_request(asked,'health.connect',{},device=other.device),
            lambda: devices.create_request(asked,'health.connect',{}),
            lambda: devices.issue_health_approval(
                asked.authority, other.viewer, {'id':open_before['id'],'metrics':['steps'],'display_id':open_before['display_id']},
                open_source=asked.open_source)]:
        with pytest.raises(MobileError) as refused:
            command()
        assert (refused.value.code,refused.value.status,refused.value.details) == ('health_connect_members_only',403,None)
    assert not devices.disconnect_health(asked, device=his.device)['disconnected']
    assert not devices.disconnect_health(asked)['disconnected']
    assert devices.erase_health(asked)['purged']
    assert values(store) == before and before
    assert his.upload(grant,2,['steps'])['accepted_seq'] == 2  # still the connected phone


@pytest.mark.parametrize('role', ['member', 'owner'])
def test_a_member_connects_his_own_beside_the_owner(phones, role):
    """Through a partner, as the owner does; 'owner': an administrator put there connects as himself too."""
    store, add = phones
    his = add('owner','his-phone').enroll()
    request = devices.create_request(invocation(),'health.connect',{},device=his.device)['request']
    claim = his.claim(request['id'])
    assert 'notice' not in claim['args']  # every App knows the words for an Avibe of one's own
    his.upload(his.consume(claim,['steps'],his.approve(claim,['steps'])),1,['steps'])
    grant = devices.health_people(invocation())['people']
    other = add('member','other-phone').enroll()
    asked = _asks(other, role)
    claim = other.claim(devices.create_request(asked,'health.connect',{},device=other.device)['request']['id'])
    assert claim['args']['notice'] == 2 and 'replaces_device_name' not in claim['args']
    approval = devices.issue_health_approval(
        asked.authority, other.viewer, {'id':claim['id'],'metrics':['steps'],'display_id':claim['display_id']},
        open_source=asked.open_source)['approval']
    other.upload(other.consume(claim,['steps'],approval),1,['steps'])
    people = devices.health_people(invocation())['people']
    assert len(people) == 2 and [p for p in people if p['self']] == [{**grant[0], 'last_contact_at': people[
        [p['self'] for p in people].index(True)]['last_contact_at']}]
    assert devices.health_status(asked)['person']['self'] and devices.health_status(asked)['device']['id'] == other.device
    assert devices.health_status(invocation())['device']['id'] == his.device


def test_whose_phone_is_connected_may_stop_his_own(phones):
    """Somebody connected before the rule can still take his phone back; the days stay until the owner clears them."""
    store, add = phones
    his, third = add('member','his-phone').enroll(), add('owner','not-connected').enroll()
    _, _, grant = his.setup(['steps'])
    his.upload(grant,1,['steps'])
    before = values(store)
    from dataclasses import replace
    bystander = _asks(replace(third, ctx=replace(third.ctx, subject='somebody-else')))
    assert not devices.disconnect_health(bystander)['disconnected']
    assert devices.disconnect_health(_asks(his)) == {'disconnected':True}
    with pytest.raises(MobileError):
        his.upload(grant,2,['steps'])
    assert values(store) == before and before


def test_erase_old_worker_cannot_clear_reconnected_history(phones):
    store, add = phones
    ctx = invocation()
    phone = add('owner','erase-phone').enroll()
    old = connect(phone,ctx,['steps'])
    with pytest.raises(MobileError,match='invalid_payload'):
        devices.erase_health(ctx,device=phone.device)
    with retire.writer() as db:
        frozen = retire.begin_erase(db,caller='local',source=store.source)
    assert values(store)
    with retire.writer() as db:
        assert retire.begin_erase(db,caller='another',source=store.source) == frozen
    with pytest.raises(MobileError):
        phone.upload(old,2,['steps'])
    retire.finish_erase(frozen, open_source=invocation().open_source)
    assert not values(store)
    new = connect(phone,ctx,['steps'])
    assert new != old
    fresh = values(store)
    assert fresh
    retire.finish_erase(frozen, open_source=invocation().open_source)
    assert values(store) == fresh and devices.health_status(ctx)['connected']
    with get_cached_sqlite_engine().connect() as db:
        assert db.scalar(select(links.links.c.grant_id)) == new
