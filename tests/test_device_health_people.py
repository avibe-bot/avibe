"""Production enrollment and upload boundaries on one temporary paired home."""
from dataclasses import replace
from datetime import datetime, timezone
import json

import pytest

from core.handlers import devices
from core.mobile_health_contract import MobileError
from tests.test_device_health_cleanup import install  # noqa: F401
from tests.test_device_health_consent import phones  # noqa: F401
from tests.test_device_health_service import _asks, connect, invocation
from tests.test_mobile_health import upload_payload


def send_count(phone, grant, count, seq=2):
    with phone.writer() as w:
        day = datetime.fromtimestamp(w.now, timezone.utc).date().isoformat()
        body = dict(upload_payload(seq=seq, day=day, names=['steps']), stream='recent', grant_id=grant)
        body['items'][0]['value']['count'] = count
        assert w.upload(phone.token, body)['accepted_seq'] == seq


def count(ctx, **options):
    return devices.health_read(ctx, ['steps'], **options)['metrics']['steps']['items'][0]['value']['count']


def test_two_people_keep_independent_grants_and_read_only_the_selected_days(phones, monkeypatch):
    store, add = phones
    owner, member = add('owner', 'one').enroll(), add('member', 'two').enroll()
    mine = connect(owner, invocation(), ['steps'])
    claim, _, theirs = member.setup(['steps'])
    assert 'replaces_device_name' not in claim['args']
    # The registry publishes consent before the phone's first upload.
    # A named status must still tell the agent whose phone has to wake up.
    pending, = [p for p in devices.health_people(invocation())['people'] if not p['self']]
    status = devices.health_status(invocation(), person=pending['id'])
    assert status['diagnostic']['code'] == 'health_approved_waiting_for_phone'
    assert status['person'] == {k: pending[k] for k in ('id', 'name', 'self')}
    member.upload(theirs, 1, ['steps'])
    send_count(owner, mine, 111)
    send_count(member, theirs, 222)
    people = devices.health_people(invocation())['people']
    assert len(people) == 2
    other, = [p for p in people if not p['self']]
    assert set(other) == {'id', 'name', 'self', 'phone', 'last_contact_at'}
    assert count(invocation()) == 111 and count(_asks(member)) == 222
    assert count(invocation(), person=other['id']) == 222
    from storage import sender_identity, mobile_read_proof
    from vibe import runtime
    from tests.test_mobile_health_read_proof import offline
    with monkeypatch.context() as patch:
        patch.setattr(sender_identity, 'resolve_sender_labels', lambda reg, subjects, **kw: dict.fromkeys(subjects, 'Sam'))
        with pytest.raises(MobileError, match='health_person_ambiguous') as ambiguous:
            devices.health_read(invocation(), ['steps'], person='sam')
        assert {p['id'] for p in ambiguous.value.details['candidates']} == {p['id'] for p in people}
    runtime.acquire_service_instance_lock()
    try:
        assert mobile_read_proof.refresh_service_proof(store) and mobile_read_proof._slot()['health']
        with monkeypatch.context() as patch:
            calls = offline(patch)
            assert count(invocation()) == 111 and not calls
            with pytest.raises(MobileError, match='instance_eligibility_unavailable'):
                count(_asks(member))
            assert calls
    finally:
        runtime.release_service_instance_lock()
    assert devices.health_status(_asks(member))['device']['id'] == member.device
    assert devices.health_status(invocation(), person=other['id'])['device']['id'] == member.device
    assert devices.health_read(_asks(member), ['steps'])['person']['id'] == other['id']
    assert devices.health_read(invocation(), ['steps'])['person']['id'] != other['id']
    with pytest.raises(MobileError, match='health_refresh_self_only') as refused:
        devices.create_request(invocation(), 'health.refresh', {'metrics': ['steps'], 'person': other['id']})
    assert refused.value.details['person'] == other
    viewer = replace(_asks(member), authority=replace(member.ctx, instance_role='viewer'))
    for fn in (devices.health_people, devices.health_status, lambda ctx: devices.health_read(ctx, ['steps'])):
        with pytest.raises(MobileError, match='health_read_forbidden'):
            fn(viewer)


def test_upgrade_preserves_published_member_and_does_not_reinstate_an_ended_owner(phones):
    from storage import device_health_source as sources, device_health_partition as partition
    from storage.device_health_retirement import writer
    from storage.device_cutover import open_paired_source

    store, add = phones
    owner, member = add('owner', 'old').enroll(), add('member', 'current').enroll()
    previous = owner.setup(['steps'])[2]
    send_count(owner, previous, 111)
    devices.disconnect_health(invocation())
    grant = member.setup(['steps'])[2]
    send_count(member, grant, 222)
    # Undo only the two new namespace choices. Real receipts, links, grants,
    # replay proofs and days remain those of the two actual enrollments.
    with writer() as reg, store.transaction() as db:
        raw, = db.execute('SELECT identity FROM channel_health_proposals WHERE id=?', (grant,)).fetchone()
        g = sources.published_grant(dict(grant=json.loads(raw), replay=None))
        old = sources._slot_key(sources.grant_owner(g))
        db.execute('UPDATE devices SET instance_id=? WHERE id=?', (g.instance, g.mobile))
        reg.exec_driver_sql('DELETE FROM state_meta WHERE key IN (?,?)', (old, partition.PARTITION))
        reg.exec_driver_sql('UPDATE state_meta SET key=? WHERE key=?', (old, sources.grant_key(g)))
    assert devices.health_status(_asks(member))['device']['id'] == member.device
    # On the first post-upgrade stop the member is still in the shared
    # namespace, not the owner's unindexed legacy phone.
    assert not devices.disconnect_health(invocation())['disconnected']
    partition.recover(open_paired_source)
    assert count(_asks(member)) == 222
    assert not devices.health_status(invocation())['connected']
    with pytest.raises(MobileError, match='grant_retired'):
        owner.upload(previous, 3, ['steps'])
    send_count(member, grant, 333, seq=3)
    connect(owner, invocation(), ['steps'])
    assert count(invocation()) == 111 and count(_asks(member)) == 333


@pytest.mark.parametrize('address', ['/api/devices/health/clear', '/api/devices/self/health-clear'])
def test_viewer_http_stop_then_clear_can_touch_only_the_callers_phone(phones, install, monkeypatch, address):
    # A direct URL must enforce the same account as the command, including
    # after demotion. The legacy HTTP fixtures have no second enrollment.
    from tests.fixtures.device_serving_origin import serving_paired_origin
    from tests import test_device_health_clear as cleared
    from tests.test_device_health_clear import clear, client, login, mock_device_access, sign_out
    monkeypatch.setattr(cleared, 'CLEAR', address)
    store, add = phones
    owner, member = add('owner', 'a').enroll(), add('member', 'b').enroll()
    send_count(owner, owner.setup(['steps'])[2], 111)
    send_count(member, member.setup(['steps'])[2], 222)
    before = retained(store, 'owner')
    mock_device_access(monkeypatch, {'member': ('viewer', 'email')})
    viewer = client(login(install, 'member', 'viewer', installation='b'))
    with serving_paired_origin(monkeypatch, install):
        assert sign_out(viewer, owner.device + '/health/revoke').status_code == 403
        assert sign_out(viewer, member.device + '/health/revoke').status_code == 200
        assert retained(store, 'member') and retained(store, 'owner') == before
        assert clear(viewer).status_code == 200
    assert not retained(store, 'member') and retained(store, 'owner') == before


@pytest.mark.parametrize('clear_owner', [True, False])
def test_clear_survives_a_damaged_receipt_without_assigning_it_to_a_member(phones, clear_owner):
    # Damage in the private store is different from a malformed registry slot.
    # Prove both custody of an unnamed phone and protection of the sound sibling.
    store, add = phones
    owner, member, other = (add(sub, sub).enroll() for sub in ('owner', 'member', 'other'))
    ids = {}
    for subject, phone in [('owner', owner), ('member', member), ('other', other)]:
        grant = phone.setup(['steps'])[2]
        send_count(phone, grant, 123)
        with store.transaction() as db:
            ids[subject] = db.execute('SELECT id FROM devices WHERE credential_hash=?', ('channel:' + grant,)).fetchone()[0]
    with store.transaction() as db:
        db.execute("UPDATE channel_health_proposals SET identity='{' WHERE id=?", (grant,))
    assert devices.erase_health(invocation() if clear_owner else _asks(member)) == {'purged': True}
    with store.transaction(read_only=True) as db:
        keep = {ids['member']} if clear_owner else {ids['owner'], ids['other']}
        assert {r[0] for r in db.execute('SELECT device_id FROM health_days')} == keep
        assert {r[0] for r in db.execute('SELECT id FROM devices')} == keep
        assert bool(db.execute('SELECT 1 FROM channel_health_proposals WHERE id=?', (grant,)).fetchone()) != clear_owner


def retained(store, account):
    with store.transaction(read_only=True) as db:
        grants = [tuple(r) for r in db.execute('SELECT * FROM channel_health_proposals ORDER BY id')
                  if json.loads(r['identity'])['account'] == account]
        ids = [json.loads(row[1])['mobile'] for row in grants]
        rows = []
        for table in ('devices', 'health_days', 'health_history', 'metric_sync', 'accesses'):
            for row in db.execute(f'SELECT * FROM {table} ORDER BY rowid'):
                if row['id' if table == 'devices' else 'device_id'] in ids:
                    rows.append(tuple(row))
        requests = db.execute("SELECT * FROM channel_requests WHERE subject=? AND operation LIKE 'health.%' ORDER BY id",
                              (account,)).fetchall()
        return grants + rows + list(map(tuple, requests))


@pytest.mark.parametrize('clear_owner', [True, False])
def test_replacement_and_interrupted_clear_leave_the_other_person_unchanged(phones, monkeypatch, clear_owner):
    from storage import device_health_personal as personal
    from core.handlers.device_schedule_recovery import recover_paired

    store, add = phones
    mine, other = ('owner', 'member') if clear_owner else ('member', 'owner')
    neighbor = add(other, 'untouched').enroll()
    send_count(neighbor, neighbor.setup(['steps'])[2], 123)
    before = retained(store, other)
    assert before
    first = add(mine, 'first').enroll()
    grant = first.setup(['steps'])[2]
    send_count(first, grant, 234)
    second = add(mine, 'second').enroll()
    claim, _, replacement = second.setup(['steps'])
    assert 'replaces_device_name' in claim['args']
    send_count(second, replacement, 345)
    with pytest.raises(MobileError, match='grant_retired'):
        first.upload(grant, 3, ['steps'])
    ctx = invocation() if clear_owner else _asks(second)
    assert count(ctx) == 345
    if not clear_owner:
        ctx = _asks(second, 'viewer')
    assert devices.disconnect_health(ctx)['disconnected']
    assert retained(store, mine) and retained(store, other) == before
    with store.transaction(read_only=True) as db:
        ids = [json.loads(r[0])['mobile'] for r in db.execute(
            'SELECT identity FROM channel_health_proposals WHERE id IN (?,?)', (grant, replacement))]
        assert len(set(ids)) == 2
    order = []
    with monkeypatch.context() as patch:
        def crash(expected, **kwargs):
            order.append(expected)
            raise OSError('simulated loss after registry commit')
        patch.setattr(personal, 'finish', crash)
        with pytest.raises(MobileError, match='private_storage_unavailable'):
            devices.erase_health(ctx)
    assert retained(store, mine) and retained(store, other) == before
    # An unrelated broken descriptor cannot own this person's clear or make
    # recovery fail after it has committed the fence. Don't delete it by guess.
    from storage import device_health_retirement as retire, device_health_source as sources
    broken = [sources.MEMBER_PREFIX + 'bad', retire._CLEANUP + 'bad']
    with retire.writer() as reg:
        for k in broken:
            reg.exec_driver_sql("INSERT INTO state_meta(key,value_json,updated_at) VALUES(?, '{', 'bad')", (k,))
    recover_paired(None)
    with retire.writer() as reg:
        assert all(retire.pending_withdrawal(reg, k) == '{' for k in broken)
    assert not retained(store, mine) and retained(store, other) == before
    with store.transaction(read_only=True) as db:
        for table in ('devices', 'metric_sync', 'health_days', 'health_history', 'health_history_gaps', 'accesses'):
            column = 'id' if table == 'devices' else 'device_id'
            assert not db.execute(f'SELECT 1 FROM {table} WHERE {column} IN (?,?)', ids).fetchone()
        assert not db.execute('SELECT 1 FROM channel_health_recent WHERE grant_id IN (?,?)', (grant, replacement)).fetchone()
    send_count(second, second.setup(['steps'])[2], 456)
    personal.finish(order[0], open_source=ctx.open_source)
    assert count(invocation() if clear_owner else _asks(second)) == 456
    assert retained(store, other) == before
