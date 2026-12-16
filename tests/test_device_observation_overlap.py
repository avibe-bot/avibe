"""Committed observation order, independent of GET completion order or process."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import multiprocessing
import re
from threading import Event, local
import time

import httpx
import pytest
from sqlalchemy import select

from core import device_channel_release, inbox_events, scheduled_tasks
from core.handlers import device_schedule_recovery, devices, mobile_health
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry, device_health_source as sources
from storage import device_link_read_proof as links, device_request_store as queue, mobile_read_proof as proof
from storage.db import get_cached_sqlite_engine
from storage.models import agent_runs
from tests.test_device_channel_service import candidate, enrollment  # noqa: F401
from tests.test_device_health_consent import install, phones  # noqa: F401
from tests.test_device_link_read_proof import channel, enroll, validated  # noqa: F401
from tests.test_device_native_health_delivery import MANIFEST, POLL, bearer, delivery, delivery_pair  # noqa: F401
from tests.test_mobile_health import upload_payload
from vibe import permissions, runtime, ui_device_channel_routes as routes


REFUSED = (503, 'instance_eligibility_unavailable')
A, B = 'person', 'successor'
RUN = 'device.health.observation-run.v1:' + sources.fingerprint('binding', 'instance')


def _row():
    with get_cached_sqlite_engine().connect() as db:
        return db.execute(select(registry.observations)).mappings().one()


def _meta(key):
    with get_cached_sqlite_engine().connect() as db:
        value = db.exec_driver_sql('SELECT value_json FROM state_meta WHERE key=?', (key,)).scalar()
        return json.loads(value) if value is not None else None


def _gate():
    with devices._live_transaction():
        return '+'


def _force(monkeypatch, order, *operations, subjects=None):
    """R: entered GET after reservation. O: committed or refused. T: left operation."""
    steps = [(Event(), Event(), Event(), Event()) for _ in operations]
    reservations = iter(enumerate(steps))  # start the next only after the previous GET entered
    worker = local()
    get, observe = devices.live_owner, devices._live_observation

    def held_get(config):
        i, (entered, answer, worker.done, worker.operate) = next(reservations)
        entered.set()
        assert answer.wait(20)
        identity = get(config)
        return {**identity, 'owner_subject': subjects[i]} if subjects else identity

    def held_observation():
        try:
            observed = observe()
        finally:
            worker.done.set()
        assert worker.operate.wait(20)  # never wait here on refusal
        return observed

    futures, results = {}, {}
    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=len(operations)) as pool:
        patch.setattr(devices, 'live_owner', held_get)
        patch.setattr(devices, '_live_observation', held_observation)
        try:
            for phase, number in order.split():
                i = int(number) - 1
                entered, answer, done, operate = steps[i]
                if phase == 'R':
                    futures[i] = pool.submit(operations[i])
                    assert entered.wait(20)
                elif phase == 'O':
                    answer.set()
                    assert done.wait(20)
                else:
                    assert phase == 'T'
                    operate.set()
                    try:
                        results[i] = futures[i].result(20)
                    except MobileError as exc:
                        results[i] = (exc.status, exc.code)
        finally:
            for _, answer, _, operate in steps:
                answer.set()
                operate.set()
    return tuple(results[i] for i in range(len(operations)))


@pytest.mark.parametrize('order,contrary', [
    ('R1 O1 T1 R2 O2 T2', '++'), ('R1 O1 R2 T1 O2 T2', '++'),
    ('R1 O1 R2 O2 T1 T2', '-+'), ('R1 O1 R2 O2 T2 T1', '-+'),
    ('R1 R2 O1 T1 O2 T2', '++'), ('R1 R2 O1 O2 T1 T2', '-+'),
    ('R1 R2 O1 O2 T2 T1', '-+'), ('R1 R2 O2 O1 T1 T2', '--'),
    ('R1 R2 O2 O1 T2 T1', '--'), ('R1 R2 O2 T2 O1 T1', '-+'),
])
@pytest.mark.parametrize('subjects', [(A, A), (A, B), (B, A)])
def test_two_tickets(enrollment, monkeypatch, order, contrary, subjects):
    _gate()  # established owner A, sequence 1
    result = _force(monkeypatch, order, _gate, _gate, subjects=subjects)
    barrier = subjects[0] != subjects[1] and order.index('O2') < order.index('O1')
    row = _row()
    assert (row['applied'], row['issued'], row['subject']) == (3 + barrier, 3 + barrier, subjects[1])
    transfer = subjects[1] == B or (subjects[0] == B and not barrier)
    assert _meta(sources.TRANSFER_ROOT) == (['instance', 'binding', 'epoch', subjects[1], 3] if transfer else None)
    expected = '++' if subjects[0] == subjects[1] else contrary
    assert result == tuple('+' if c == '+' else REFUSED for c in expected)


@pytest.mark.parametrize('initial', [None, A])
def test_first_or_changed_answer_does_not_rescue_its_twin(enrollment, monkeypatch, initial):
    if initial:
        _gate()
    assert _force(monkeypatch, 'R1 R2 O2 T2 O1 T1', _gate, _gate, subjects=(B, B)) == (REFUSED, '+')


@pytest.mark.parametrize('order,subjects,held,barrier', [
    ('R1 R2 O2 O1 T1 T2', (B, A), 2, True),  # late contrary result between O and T
    ('R1 R2 O2 R3 O1 T1 T2 R4 O4 T4 O3 T3', (B, A, A, A), 3, True),  # above applied, below barrier
    ('R1 R2 O2 T2 R3 O3 T3 O1 T1', (A, B, A), 1, False),
    ('R1 O1 R2 O2 T2 R3 O3 T3 T1', (A, B, A), 1, False),
    ('R1 R2 R3 O1 T1 O2 T2 R4 O4 T4 O3 T3', (B, A, A, A), 3, False),  # lower B → A before O
    ('R1 R2 R3 O1 T1 O2 T2 O3 R4 O4 T4 T3', (B, A, A, A), 3, False),  # lower B → A before T
])
def test_held_issuer_cannot_cross_a_cut(enrollment, monkeypatch, order, subjects, held, barrier):
    token, challenge = candidate()
    code = devices.issue_link(enrollment, 'instance', {'challenge': challenge})['code']
    devices.redeem_link({'code': code, 'credential': token}, None)

    def issue():
        return devices.issue_link(enrollment, 'instance', {'challenge': candidate()[1]})

    operations = [_gate] * len(subjects)
    operations[held - 1] = issue
    result = _force(monkeypatch, order, *operations, subjects=subjects)
    assert result[held - 1] == REFUSED
    row = _row()
    assert row['subject'] == A and row['issued'] == row['applied'] == 2 + len(subjects) + barrier
    if barrier:
        assert result[0] == REFUSED and _meta(sources.TRANSFER_ROOT) is None
    else:
        assert _meta(sources.TRANSFER_ROOT) == ['instance', 'binding', 'epoch', A, 2 + (2 if held == 3 else 3)]
    with get_cached_sqlite_engine().connect() as db:
        assert db.scalar(select(registry.codes.c.digest).where(registry.codes.c.digest.is_not(None))) is None
        with pytest.raises(MobileError, match='link_revoked'):
            registry.known_device(db, token, int(time.time()))
    assert issue()['code']  # the installation itself survived; the bearer was not the gate


def test_phone_wake(delivery, monkeypatch):
    store, phone, native = delivery
    _, _, grant = phone.setup(['steps'])
    rid = phone.enqueue('health.refresh', ['steps'], session='origin')
    assert rid
    today = datetime.now(timezone.utc).date().isoformat()
    days = dict(upload_payload(seq=4, day=today, names=['steps'], empty=True), grant_id=grant, stream='recent')

    def send(method, path, body):
        def request():
            with httpx.Client(base_url=native.base_url, trust_env=False, timeout=40) as client:
                return client.request(method, path, json=body, headers=bearer(phone))
        return request

    before = _row()['issued']
    replies = _force(monkeypatch, 'R1 R2 R3 O1 O3 T3 O2 T2 T1',
                     send('PUT', routes.MANIFEST_PATH, MANIFEST), send('PUT', routes.DAYS_PATH, days),
                     send('POST', routes.CLAIM_PATH, {**POLL, 'request_id': rid}))
    assert _row()['issued'] == before + 3
    statuses = [(r.status_code, r.json().get('code')) for r in replies]
    assert statuses == [(200, None)] * 3, str(statuses)
    manifest, ack, claimed = (r.json() for r in replies)
    assert (manifest['link_epoch'], manifest['grant_id']) == (phone.epoch, grant)
    assert (ack['grant_id'], ack['accepted_seq']) == (grant, 4)
    claim, = claimed['requests']
    assert (claim['id'], claim['link_epoch']) == (rid, phone.epoch)
    with store.transaction(read_only=True) as db:
        assert db.execute('SELECT device_seq FROM devices WHERE revoked_at IS NULL').fetchone()[0] == 4
        assert queue.lookup(db, phone.epoch, rid)['lease_token'] == claim['lease_token']


@contextmanager
def _during_get(monkeypatch, operation):
    """Run another writer in the unlocked GET gap, never within a DB transaction."""
    get = permissions._get_current_permissions

    def held(config):
        with monkeypatch.context() as inner:
            inner.setattr(permissions, '_get_current_permissions', get)
            operation()
        return get(config)

    with monkeypatch.context() as patch:
        patch.setattr(permissions, '_get_current_permissions', held)
        yield


@pytest.mark.parametrize('first', ['sweep', 'manifest', 'observed-manifest'])
def test_minute_pass_and_manifest(channel, monkeypatch, first):
    cfg, _, calls = channel
    token, epoch = enroll(channel)
    calls.clear()
    ticks = [100]
    monkeypatch.setattr(proof, 'suspend_elapsed', lambda: ticks[0])

    def sweep():
        assert proof.refresh_service_proof(periodic=True)

    def manifest():
        ticks[0] = 101
        assert devices.report_manifest(token, MANIFEST)['link_epoch'] == epoch

    if first == 'observed-manifest':
        observe = devices._live_observation

        def after_observation():
            result = observe()
            sweep()
            return result

        monkeypatch.setattr(devices, '_live_observation', after_observation)
        manifest()
    else:
        with _during_get(monkeypatch, manifest if first == 'sweep' else sweep):
            (sweep if first == 'sweep' else manifest)()
    assert len(calls) == 2 and validated(cfg)
    slot = proof._slot()
    assert slot['verified'] == (100 if first == 'sweep' else 101) and slot['witness'][1] == epoch


@pytest.mark.parametrize('veto', ['witness', 'slot'])
def test_equal_observation_cannot_restore_a_vetoed_proof(channel, veto):
    cfg, _, _ = channel
    token, _ = enroll(channel)
    reservation = links.reserve(cfg)
    assert reservation.slot
    answer = mobile_health.live_owner(cfg)
    devices.report_manifest(token, MANIFEST)
    if veto == 'witness':
        with get_cached_sqlite_engine().begin() as db:
            registry.close_admission(db, token, int(time.time()))
    else:
        assert links.reserve(cfg).slot != reservation.slot
    assert not links.publish_base(reservation, answer)
    assert validated(cfg) is None


@pytest.mark.parametrize('mode', ['paired', 'already-observed', 'opener'])
def test_private_sweep_requires_exact_ticket(channel, monkeypatch, mode):
    from storage.device_cutover import open_paired_source
    cfg, _, calls = channel
    enroll(channel)
    calls.clear()
    if mode == 'paired':
        with _during_get(monkeypatch, _gate):
            assert not links.coordinated_refresh(None, periodic=False, open_source=open_paired_source)
    else:
        reservation = links.reserve(cfg)
        assert reservation.slot
        answer = mobile_health.live_owner(cfg)
        if mode == 'already-observed':
            owner = registry.Owner(reservation.scope[2], reservation.scope[0], answer['owner_subject'], reservation.scope[1])
            with get_cached_sqlite_engine().begin() as db:
                assert registry.observe(db, owner, reservation.ticket, int(time.time()))
        _gate()
        assert not links.publish_base(reservation, answer, already_observed=mode == 'already-observed',
                                      open_source=open_paired_source if mode == 'opener' else None)
    assert len(calls) == 2 and validated(cfg) is None
    assert links.coordinated_refresh(None, periodic=False, open_source=open_paired_source)


def test_private_identity_requires_exact_ticket(phones, monkeypatch):
    store, _ = phones
    with _during_get(monkeypatch, _gate), pytest.raises(MobileError, match=REFUSED[1]):
        mobile_health.current_identity(store)
    assert mobile_health.current_identity(store)['owner_subject'] == 'owner'


def test_instance_repair_stays_exact_with_established_row(phones, install, monkeypatch):
    from storage.device_health_instance_repair import reconcile
    from tests.test_device_health_service import connect
    store, add = phones
    ctx = devices.invocation()
    connect(add('owner', 'repair').enroll(), ctx, ['steps'])
    install.remote_access.vibe_cloud.instance_id = 'inst_repaired'
    install.save()
    _gate()  # the repaired instance already has a live owner
    runtime.acquire_service_instance_lock()
    try:
        with _during_get(monkeypatch, _gate), pytest.raises(MobileError, match=REFUSED[1]):
            reconcile(ctx.open_source)
        assert store.active_device()
        assert reconcile(ctx.open_source) and not store.active_device()
    finally:
        runtime.release_service_instance_lock()


def _reserve(owner):
    with devices._scope_write((owner.instance, owner.binding, owner.pairing_epoch)) as db:
        return registry.reserve_observation(db, owner.binding, owner.instance)


def _apply(owner, ticket):
    with devices._scope_write((owner.instance, owner.binding, owner.pairing_epoch)) as db:
        return registry.observe(db, owner, ticket, int(time.time()))


def _overtake(owner, barrier):
    if barrier:
        late = _reserve(owner)
    _gate()
    if barrier:
        other = registry.Owner(owner.binding, owner.instance, 'other', owner.pairing_epoch)
        assert not _apply(other, late)


@pytest.mark.parametrize('barrier', [False, True])
def test_prepared_observation_rechecked_at_each_alert_release(phones, monkeypatch, barrier):
    from core.handlers.device_health_commands import alert_release
    _, add = phones
    phone = add('owner', 'prepared').enroll()
    rid = phone.enqueue()
    ctx = devices.invocation()
    observation = devices._live_observation()
    with alert_release(ctx, rid, observation) as first:
        assert first[-1] is observation
    _overtake(observation[0], barrier)
    monkeypatch.setattr(devices, 'live_owner', lambda _: pytest.fail('prepared release made a new GET'))
    if barrier:
        with pytest.raises(MobileError, match=REFUSED[1]), alert_release(ctx, rid, observation):
            pytest.fail('released after barrier')
    else:
        with alert_release(ctx, rid, observation) as second:
            assert second[-1] is observation


@pytest.mark.parametrize('barrier', [False, True])
def test_callback_rechecks_before_run_and_publishes_after_commit(delivery, monkeypatch, barrier):
    store, phone, _ = delivery
    rid = phone.enqueue(session='origin')
    with store.transaction() as db:
        req = queue.lookup(db, phone.epoch, rid)
        queue.update_request(db, req, 'deadline=?', (time.time() - 1,))
    release = devices._observed_transaction
    calls, published = [], []

    def overtake(observation, *, callback=False):
        if callback:
            calls.append(True)
            _overtake(observation[0], barrier)
        return release(observation, callback=callback)

    def committed():
        with get_cached_sqlite_engine().connect() as db:
            return db.scalars(select(agent_runs.c.id).where(agent_runs.c.source_actor == 'device:' + rid)).all()

    def event(kind, payload):
        if kind == inbox_events.RUNS_UPDATED_EVENT and payload['run_id'] == req['callback_run']:
            published.append(committed())

    monkeypatch.setattr(devices, '_observed_transaction', overtake)
    subscription = inbox_events.bus.subscribe_callback(event)
    try:
        if barrier:
            with pytest.raises(MobileError, match=REFUSED[1]):
                device_schedule_recovery.recover(scheduled_tasks.TaskExecutionStore())
        else:
            assert device_schedule_recovery.recover(scheduled_tasks.TaskExecutionStore())[1]
    finally:
        inbox_events.bus.unsubscribe(subscription)
    assert calls == [True]
    assert committed() == ([] if barrier else [req['callback_run']])
    assert published == ([] if barrier else [[req['callback_run']]])


def test_overtaking_never_renews_the_older_clock(enrollment, monkeypatch):
    _gate()
    now = [100.0]
    monkeypatch.setattr(devices, 'suspend_elapsed', lambda: now[0])
    older = devices._live_observation()
    now[0] = 200
    _gate()
    for instant in (99, 280):
        now[0] = instant
        with pytest.raises(MobileError, match=REFUSED[1]), devices._observed_transaction(older):
            pytest.fail('expired observation entered operation')
    now[0] = 279.999
    with devices._observed_transaction(older) as (_, _, _, started):
        assert started == 100


def test_private_writer_rechecks_original_age_after_overtake(phones, monkeypatch):
    from core.handlers import device_health_transaction as tx
    store, add = phones
    phone = add('owner', 'expiry').enroll()
    rid = phone.enqueue()
    ticks = [100]
    monkeypatch.setattr(devices, 'suspend_elapsed', lambda: ticks[0])
    monkeypatch.setattr(tx, 'suspend_elapsed', lambda: ticks[0])
    observed = devices._live_observation()
    ticks[0] = 200
    _gate()
    ticks[0] = 279.999
    entered = False
    with pytest.raises(MobileError, match=REFUSED[1]):
        with tx.live_writer(observation=observed, open_source=devices.invocation().open_source) as w:
            entered = True
            req = queue.lookup(w.private, phone.epoch, rid)
            queue.update_request(w.private, req, 'deadline=?', (1,))
            ticks[0] = 280
    assert entered
    with store.transaction(read_only=True) as db:
        assert queue.lookup(db, phone.epoch, rid)['deadline'] != 1


def test_exact_replay_at_observation_cannot_release(enrollment, monkeypatch):
    _gate()
    observe = registry.observe

    def replay(*args, **kwargs):
        assert observe(*args, **kwargs)
        assert not observe(*args, **kwargs)
        return True

    monkeypatch.setattr(registry, 'observe', replay)
    _gate()


def test_superseded_transfer_cannot_settle(enrollment):
    from storage.device_health_retirement import settle_fresh_transfer
    _gate()
    other = registry.Owner('binding', 'instance', B, 'epoch')
    ticket = _reserve(other)
    assert _apply(other, ticket) and _apply(other, _reserve(other))
    with devices._scope_write(('instance', 'binding', 'epoch')) as db:
        settle_fresh_transfer(db, other, ticket, lambda _: pytest.fail('opened private store'), started=0)
    assert _meta(sources.TRANSFER_ROOT) == ['instance', 'binding', 'epoch', B, ticket]


@pytest.mark.parametrize('gap', ['during-get', 'before-reservation'])
def test_old_format_advance_cannot_be_extended(enrollment, monkeypatch, gap):
    _gate()
    held = devices._live_observation()
    older, later = _reserve(held[0]), _reserve(held[0])
    get = devices.live_owner

    def old_writes():
        # Two advances by a build which knows only the observations row. Same final pair.
        for ticket, subject in [(older, B), (later, A)]:
            with devices._scope_write(('instance', 'binding', 'epoch')) as db:
                db.execute(registry.observations.update().values(applied=ticket, subject=subject))

    def lookup(cfg):
        old_writes()
        return get(cfg)

    if gap == 'before-reservation':
        old_writes()
    else:
        monkeypatch.setattr(devices, 'live_owner', lookup)
    _gate()  # exact T is still usable after invalidation
    monkeypatch.setattr(devices, 'live_owner', get)
    for _ in range(2):
        with pytest.raises(MobileError, match=REFUSED[1]), devices._observed_transaction(held):
            pytest.fail('pre-gap ticket admitted')
        _gate()  # a fresh equal answer cannot revive it


def _damage(raw):
    with get_cached_sqlite_engine().begin() as db:
        db.exec_driver_sql('INSERT OR REPLACE INTO state_meta(key,value_json,updated_at) '
                           'VALUES(?,CAST(? AS TEXT),CURRENT_TIMESTAMP)', (RUN, raw))


@pytest.mark.parametrize('bad', [b'\xff', b' ' * 257, b'true', b'1.0', b'-1'],
                         ids=['not-utf8', 'oversized', 'boolean', 'float', 'negative'])
def test_bad_run_degrades_to_exact_then_heals(enrollment, monkeypatch, bad):
    _gate()
    inc = 'a' * 32
    prefix = ('{"inc":"' + inc + '","through":').encode()
    raw = prefix + (b'1' + bad if bad.startswith(b' ') else bad) + b'}'
    _damage(raw)
    get = devices.live_owner
    captured = []

    def damage_before_commit(config):
        # Inspect after the overlap assertion: at applied=1, true and 1.0 must not compare equal.
        with get_cached_sqlite_engine().connect() as db:
            captured.append(db.exec_driver_sql('SELECT CAST(value_json AS BLOB) FROM state_meta WHERE key=?', (RUN,)).scalar())
        _damage(raw)
        return get(config)

    with monkeypatch.context() as patch:
        patch.setattr(devices, 'live_owner', damage_before_commit)
        _gate()  # malformed after R, still gets its own T
    _damage(raw)
    held = devices._live_observation()
    _damage(raw)
    with devices._observed_transaction(held):  # malformed between O and exact T
        pass
    repaired = devices._live_observation()
    _gate()
    with devices._observed_transaction(repaired):
        pass
    seeded = json.loads(captured[0])
    assert seeded['inc'] != inc and seeded['through'] == 1
    marker = _meta(RUN)
    assert marker['through'] == _row()['applied']
    assert marker['inc'] != inc and re.fullmatch('[a-f0-9]{32}', marker['inc'])


def test_bad_run_cannot_prevent_late_revocation(enrollment):
    token, challenge = candidate()
    code = devices.issue_link(enrollment, 'instance', {'challenge': challenge})['code']
    devices.redeem_link({'code': code, 'credential': token}, None)
    other = registry.Owner('binding', 'instance', B, 'epoch')
    late = _reserve(other)
    _gate()
    _damage(b'\xff')
    assert not _apply(other, late)
    assert _row()['applied'] == late + 2
    with get_cached_sqlite_engine().connect() as db, pytest.raises(MobileError, match='link_revoked'):
        registry.known_device(db, token, int(time.time()))


def _child(pipe):
    """A new interpreter, not the parent's SQLite pool, lock or observation objects."""
    device_channel_release.SHIPS_V1 = True

    def get(config):
        pipe.send('reserved')
        assert pipe.poll(30)
        answer = pipe.recv()
        if answer is None:
            raise SystemExit(0)  # exit in the GET gap, leaving only the issued number
        return answer

    devices.live_owner = get
    try:
        observation = devices._live_observation()
        pipe.send('observed')
        assert pipe.poll(30)
        if pipe.recv():
            with devices._observed_transaction(observation):
                pass
            pipe.send('operated')
    except MobileError as exc:
        pipe.send((exc.status, exc.code))
    finally:
        pipe.close()


@pytest.mark.parametrize('cut', ['GET', 'operation', 'exit-after-R', 'exit-after-O'])
def test_independent_process_on_one_home(channel, cut):
    cfg, _, _ = channel
    token, _ = enroll(channel)
    owner = devices.live_owner(cfg)
    ctx = multiprocessing.get_context('spawn')
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_child, args=(child,))

    def receive():
        assert parent.poll(30)
        return parent.recv()

    process.start()
    child.close()
    try:
        assert receive() == 'reserved'
        if cut == 'GET':
            devices.report_manifest(token, MANIFEST)
        parent.send(None if cut == 'exit-after-R' else owner)
        if cut != 'exit-after-R':
            assert receive() == 'observed'
            if cut == 'operation':
                devices.report_manifest(token, MANIFEST)
            parent.send(cut != 'exit-after-O')
            if cut != 'exit-after-O':
                assert receive() == 'operated'
    finally:
        parent.close()
        process.join(30)
    assert process.exitcode == 0
    row = _row()
    assert row['issued'] - row['applied'] == int(cut == 'exit-after-R')
    assert devices.report_manifest(token, MANIFEST)['link_epoch']
