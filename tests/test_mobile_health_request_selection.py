"""Health request selection and settlement in the moved queue, independent of CLI rendering."""
import pytest

from core.handlers import device_schedule, devices
from core.mobile_health_contract import LEGACY_METRICS, METRICS, MobileError
from tests.test_device_health_cleanup import install  # noqa: F401
from tests.test_device_health_consent import phones  # noqa: F401


def settle(phone, claim, names):
    data = {key: claim[key] for key in ('id', 'operation', 'lease_token', 'generation', 'item_id')}
    data['receipt'] = {'outcome': 'succeeded', 'result': {'metrics': dict.fromkeys(names, 'empty')}}
    return device_schedule.result(phone.token, data, open_source=devices.invocation().open_source)['state']


@pytest.mark.parametrize('names', [LEGACY_METRICS, METRICS])
def test_connect_selects_from_the_committed_scope_at_enqueue(phones, names):
    store, add = phones
    p = add('owner','parallel-connect').enroll()
    assert store.active_device() is None
    # Another caller completes its setup before the second writer gets the queue.
    initial, _, grant = p.setup(list(names))
    p.upload(grant, 1, names)
    assert settle(p, initial, names) == 'done'
    selected = p.enqueue()
    if names == METRICS:
        assert selected is None
    else:
        expansion = p.claim(selected)
        assert expansion['args'] == {'confirmed_metrics': list(names), 'metrics': [m for m in METRICS if m not in names]}
    with store.transaction(read_only=True) as db:
        assert db.execute('SELECT count(*) FROM health_days').fetchone()[0] == len(names)
        assert db.execute('SELECT count(*) FROM devices WHERE revoked_at IS NULL').fetchone()[0] == 1


@pytest.mark.parametrize('expansion', [False, True])
def test_connect_requires_both_recent_upload_and_original_result(phones, expansion):
    _, add = phones
    p = add('owner','pending-connect').enroll()
    seq = 1
    if expansion:
        initial, _, grant = p.setup(list(LEGACY_METRICS))
        p.upload(grant, seq, LEGACY_METRICS)
        assert settle(p, initial, LEGACY_METRICS) == 'done'
        seq += 1
    metrics = [m for m in METRICS if not expansion or m not in LEGACY_METRICS]
    claim, _, grant = p.setup(metrics)
    ctx = devices.invocation()
    def state():
        row = devices.show_request(ctx, claim['id'])['request']
        assert row['id'] == claim['id']
        return row['state']
    with pytest.raises(MobileError, match='incomplete_window'):
        settle(p, claim, metrics)
    before = state()
    assert before in ('waiting_for_device', 'waiting_for_user')
    p.upload(grant, seq, metrics)
    assert state() == before
    assert settle(p, claim, metrics) == state() == 'done'


def test_fully_confirmed_phone_without_sync_evidence_selects_refresh(phones):
    _, add = phones
    p = add('owner','refresh').enroll()
    _, _, grant = p.setup(list(METRICS))
    claim = p.claim(p.enqueue())
    assert claim['operation'] == 'health.refresh' and claim['args']['metrics'] == list(METRICS)
    assert not p.acked(claim)
    p.upload(grant, 1, METRICS)
    assert settle(p, claim, METRICS) == 'done'
    assert p.enqueue() is None


def test_hrv_refresh_requires_its_own_covering_receipt_after_expansion(phones):
    _, add = phones
    p = add('owner','expanded').enroll()
    initial, _, old_grant = p.setup(list(LEGACY_METRICS))
    p.upload(old_grant, 1, LEGACY_METRICS)
    assert settle(p, initial, LEGACY_METRICS) == 'done'
    old = p.claim(p.enqueue('health.refresh', list(LEGACY_METRICS)))
    p.upload(old_grant, 2, LEGACY_METRICS)
    assert settle(p, old, LEGACY_METRICS) == 'done'
    _, _, grant = p.setup([m for m in METRICS if m not in LEGACY_METRICS])
    new = p.claim(p.enqueue('health.refresh', ['hrv']))
    assert new['id'] != old['id'] and new['args']['metrics'] == ['hrv']
    # Even a successful new-grant upload covering the former four is insufficient.
    p.upload(grant, 3, LEGACY_METRICS)
    with pytest.raises(MobileError, match='incomplete_window'):
        settle(p, new, ['hrv'])
    p.upload(grant, 4, ['hrv'])
    assert settle(p, new, ['hrv']) == 'done'
