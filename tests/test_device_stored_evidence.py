"""Stored evidence at the registry, native receipt and serving boundaries."""
import time
from types import SimpleNamespace

import pytest

from core.handlers import device_schedule as service
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry
from storage.db import get_cached_sqlite_engine
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.test_device_channel_registry import OWNER, engine as engine, issue, redeem, write
from tests.test_device_channel_schedule_flow import create, paired_store, retained_result, started_flow as started_flow
from tests.test_device_channel_service import enrollment as enrollment
from vibe import ui_device_channel_routes as routes


@pytest.mark.parametrize('damage,state', [
    ('none', 'usable'), ('idle', 'idle-expired'), ('replaced', 'ended'),
    ('epoch_and_idle', 'indeterminate'), ('nul', 'indeterminate'), ('blob', 'indeterminate'),
    ('future', 'indeterminate'), ('text_activity', 'indeterminate'), ('revoked_and_invalid', 'ended'),
])
def test_registry_state_table(engine, damage, state):
    token, code = issue(engine)
    epoch = redeem(engine, code, token)['link_epoch']
    now = 101 + registry.IDLE if damage in ('idle', 'epoch_and_idle') else 102
    with write(engine) as db:
        if damage in ('epoch_and_idle', 'revoked_and_invalid'):
            db.exec_driver_sql("UPDATE device_channel_links SET epoch=CAST(x'ff' AS TEXT)")
        if damage == 'revoked_and_invalid':
            db.execute(registry.links.update().values(revoked_at=102))
        if damage == 'nul':
            db.execute(registry.links.update().values(epoch='a'*31+'\x00'))
        if damage == 'blob':
            db.execute(registry.links.update().values(epoch=b'a'*32))
        if damage in ('future','text_activity'):
            db.execute(registry.links.update().values(last_seen=103 if damage=='future' else 'bad'))
        expected = 'd'*32 if damage == 'replaced' else epoch
        row, = registry.read_links(db, registry.scoped(registry.links, OWNER, 'first'), now, expected_epoch=expected)
        assert row['link_state'] == state
        if state != 'usable':
            assert row == {'device_id':'first', 'link_state':state}
        if damage != 'replaced':  # A credential lookup does not supply an expected epoch.
            if state == 'usable':
                assert registry.known_device(db, token, now)['device_id'] == 'first'
            else:
                with pytest.raises(MobileError) as exc:
                    registry.known_device(db, token, now)
                assert exc.value.status == (503 if state == 'indeterminate' else 403)
        assert registry.active_link_locked(db, instance_id=OWNER.instance, binding=OWNER.binding,
            owner_subject=OWNER.subject, pairing_epoch=OWNER.pairing_epoch, device_id='first', epoch=expected,
            now=now) == (state == 'usable')


@pytest.mark.parametrize('poll,until', [('bad', 105), ('all:'+32*'a', 'bad'), ('all:'+32*'a', float('inf'))])
def test_bad_poll_is_not_presence_or_loss_of_link(engine, poll, until):
    token, code = issue(engine)
    redeem(engine, code, token)
    with write(engine) as db:
        db.exec_driver_sql('UPDATE device_channel_links SET poll_id=?,poll_until=?', (poll,until))
        row = registry.known_device(db,token,102)
        assert row['link_state'] == 'usable' and not service.present(row,'alarm.create',102)


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('field,bad', [('epoch','bad'), ('receipt','{}'), ('lease_token','bad'), ('generation',0)])
def test_retained_receipt_cannot_be_discarded_after_failed_read(started_flow, field, bad):
    ctx, _, _, post = started_flow
    create(ctx)
    payload = retained_result(post)
    assert post(routes.RESULT_PATH, payload).json() == {'device_channel': 1, 'state':'done'}
    with paired_store().transaction() as db:
        db.execute(f'UPDATE channel_requests SET {field}=? WHERE id=?', (bad,payload['id']))
    response = post(routes.RESULT_PATH, payload)
    assert (response.status_code, response.json()['code']) == (503,'private_storage_unavailable')


def test_installed_without_link_is_not_proven_retired(engine):
    token, code = issue(engine)
    redeem(engine, code, token)
    with write(engine) as db:
        db.execute(registry.links.delete())
        with pytest.raises(MobileError) as exc:
            registry.known_device(db, token, 105)
        assert (exc.value.status, exc.value.code) == (503,'instance_eligibility_unavailable')


def test_explicit_revocation_fences_indeterminate_credential(engine):
    token, code = issue(engine)
    redeem(engine, code, token)
    with write(engine) as db:
        db.exec_driver_sql("UPDATE device_channel_links SET epoch=CAST(x'ff' AS TEXT)")
        rows = registry.revoke(db, registry.scoped(registry.links, OWNER, 'first'), 105)
        assert rows == [{'device_id':'first','link_state':'indeterminate'}]
        with pytest.raises(MobileError) as exc:
            registry.known_device(db, token, 106)
        assert (exc.value.status, exc.value.code) == (403,'link_revoked')


@pytest.mark.no_sqlite_template
def test_native_activity_is_final_admitted_stamp(started_flow, monkeypatch):
    ctx, _, _, post = started_flow
    create(ctx)
    now = int(time.time()) + 1
    monkeypatch.setattr(service, 'time', SimpleNamespace(time=lambda:now, monotonic=time.monotonic))
    original = service.Admission.decide
    samples = []
    def decide(self, **kw):
        stamp = original(self, **kw) + len(samples)
        samples.append(stamp)
        return stamp
    monkeypatch.setattr(service.Admission, 'decide', decide)
    res = post(routes.CLAIM_PATH, {'wait_seconds':0,'allow_create':True,'exclude':[]})
    assert res.status_code == 200 and len(samples) >= 2
    with get_cached_sqlite_engine().connect() as db:
        assert db.scalar(registry.links.select().with_only_columns(registry.links.c.last_seen)) == int(samples[-1])
