"""Verify both commit cuts and continuation of an actual legacy phone enrollment."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import secrets

import pytest
from sqlalchemy import select

from core.handlers import device_health_transaction as tx, devices, mobile_health
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry, device_health_registry as legacy
from storage import device_health_source as source, device_health_owner_checks as checks, mobile_health_history as history
from storage import mobile_store
from storage.db import get_cached_sqlite_engine
from storage.models import state_meta
from tests.test_device_health_cleanup import code_for, install  # noqa: F401
from tests.test_device_health_consent import phones  # noqa: F401
from tests.test_mobile_health import upload_payload


def legacy_phone(store, phone):
    identity, payload = code_for(store,phone.viewer,legacy_initial=True)
    paired = legacy.pair(store,payload,identity)
    return paired, identity


def paired_writer():
    return tx.live_writer(open_source=devices.invocation().open_source)


def index(store):
    with devices._live_transaction() as (reg,owner,_,_started):
        observed = store.active_device()
        identity = dict(id=owner.instance,owner='owner@test.invalid',owner_subject=owner.subject)
        mobile_health.reconcile_live_owner(store,identity,observed,True,reg,owner.binding)
    with paired_writer() as w:
        source.index_legacy(w.reg,w.private,w.owner,w.now)


@pytest.mark.parametrize('replace_first',[False,True])
def test_only_current_proven_legacy_installation_can_be_adopted(phones, replace_first):
    store, add = phones
    a,b = add('owner','old-installation'),add('owner','current-installation')
    old, _ = legacy_phone(store,a)
    current, identity = legacy_phone(store,b)
    device = store.authenticate(current['credential'],identity)
    store.upload(device,dict(upload_payload(names=['steps'],seq=21),stream='recent'))
    with store.transaction() as db:
        assert db.execute('SELECT COUNT(*) FROM devices WHERE revoked_at IS NULL').fetchone()[0] == 2
        before = tuple(db.execute('SELECT id,device_id,state,callback_run,waiter_id FROM requests WHERE device_id=?',
                                  (current['device_id'],)).fetchone())
        frontier = history.progress(db,current['device_id'])
        assert frontier[0] is not None
    index(store)
    wrong, wrong_code = a.admission()
    raw, code = b.admission()
    for candidate, admission, prior in [(wrong,wrong_code,current['credential']),(raw,code,old['credential']),
                                        (raw,code,secrets.token_urlsafe(32))]:
        with pytest.raises(MobileError), paired_writer() as w:
            w.adopt(admission,candidate,prior)
    if replace_first:
        c = add('member','new-installation').enroll()
        claim, _, gid = c.setup(['sleep'])
        assert claim['args']['replaces_device_name'] == 'Work device'
        with paired_writer() as w:
            assert w.recover(c.token,gid)[2]['device_seq'] == 0
            registry.revoke(w.reg,registry.scoped(registry.links,w.owner,c.device,link_subject=c.ctx.subject),int(w.now))
        # Re-indexing must not select an older released row after replacement.
        # The released owner-migration prelude is not part of this operation.
        with paired_writer() as w:
            source.index_legacy(w.reg, w.private, w.owner, w.now)
        with pytest.raises(MobileError), paired_writer() as w:
            w.adopt(code,raw,current['credential'])
    else:
        with paired_writer() as w:
            reply = w.adopt(code,raw,current['credential'])
            assert reply['device_id'] == b.device
        # Recover only with the candidate after a lost reply.
        with paired_writer() as w:
            link = registry.known_device(w.reg,raw,w.now)
            grant, _, dev = w.recover(raw,link['grant_id'])
            assert grant.mobile == current['device_id'] and dev['device_seq'] == 21
            assert json.loads(dev['metrics']) == ['steps'] and history.progress(w.private,grant.mobile) == frontier
            assert tuple(w.private.execute('SELECT id,device_id,state,callback_run,waiter_id FROM requests WHERE id=?',
                                           (before[0],)).fetchone()) == before
        with pytest.raises(MobileError), paired_writer() as w:
            w.adopt(code,raw,current['credential'])
    with paired_writer() as w:
        assert w.reg.scalar(select(registry.digests.c.state).where(
            registry.digests.c.digest == registry.digest(current['credential']))) == 'adoption_spent'


@pytest.mark.parametrize('adopted',[True,False])
def test_native_activity_preserves_exact_source_through_normal_cleanup(phones,monkeypatch,adopted):
    store, add = phones
    p = add('owner','active-source')
    if adopted:
        old, _ = legacy_phone(store,p)
        index(store)
        raw, code = p.admission()
        with paired_writer() as w:
            reply = w.adopt(code,raw,old['credential'])
        p.token,p.epoch = raw,reply['link_epoch']
        manifest = devices.report_manifest(raw,dict(contract=1,app_version='1',os_version='1',timezone='UTC',
                                                    capabilities={'health':'available'}), open_source=devices.invocation().open_source)
        gid = manifest['grant_id']
    else:
        p.enroll()
        _, _, gid = p.setup(['steps'])
    now = datetime.now(timezone.utc)
    last = (now-timedelta(days=59)).isoformat()
    with paired_writer() as w:
        grant,link,_ = w.recover(p.token,gid)
        w.private.execute('UPDATE devices SET last_seen=? WHERE id=?',(last,grant.mobile))
        w.reg.execute(registry.links.update().where(source._link_key(w.owner,link)).values(
            last_seen=int(datetime.fromisoformat(last).timestamp())))
    assert p.enqueue('health.refresh',['steps'])  # service-side, not contact with this phone
    with pytest.raises(MobileError):
        p.upload(gid,1,['sleep'])  # a rejected upload commits no activity
    with store.transaction(read_only=True) as db:
        assert db.execute('SELECT last_seen FROM devices WHERE id=?',(grant.mobile,)).fetchone()[0] == last
    p.upload(gid,1,['steps'])
    with monkeypatch.context() as patch:
        patch.setattr(mobile_store,'_now',lambda:(now+timedelta(days=2)).isoformat())
        store.cleanup()
    with store.transaction(read_only=True) as db:
        seen,revoked = db.execute('SELECT last_seen,revoked_at FROM devices WHERE id=?',(grant.mobile,)).fetchone()
        assert seen > last and revoked is None
    assert p.upload(gid,2,['steps'])['accepted_seq'] == 2


def test_pending_owner_check_preserves_code_and_adoption_right(phones):
    store, add = phones
    p = add('owner','checked-installation')
    old, _ = legacy_phone(store,p)
    index(store)
    raw,code = p.admission()
    with paired_writer() as w:
        checks.queue(w.reg,binding=w.owner.binding,epoch=w.owner.pairing_epoch,subject=w.owner.subject,
                     device=p.device,email='',now=int(w.now))
        assert w.reg.scalar(select(checks.checks.c.operation).where(checks.checks.c.mobile_id == old['device_id']))
    with pytest.raises(MobileError) as exc, paired_writer() as w:
        w.adopt(code,raw,old['credential'])
    assert exc.value.status == 503
    with paired_writer() as w:
        w.reg.execute(checks.checks.delete().where(checks.checks.c.mobile_id == old['device_id']))
        assert w.adopt(code,raw,old['credential'])['device_id'] == p.device


@pytest.mark.parametrize('observations',['same','transfer-and-return','delayed-contrary'])
def test_adoption_requires_one_unbroken_observed_owner_interval(phones, observations):
    store, add = phones
    p = add('owner','indexed')
    old, _ = legacy_phone(store,p)
    index(store)
    with paired_writer() as w:
        owner,now = w.owner,int(w.now)
    other = replace(owner,subject='other-owner')
    engine = get_cached_sqlite_engine()

    def reserve():
        with engine.begin() as db:
            return registry.reserve_observation(db,owner.binding,owner.instance)

    def observe(actor,ticket):
        with engine.begin() as db:
            return registry.observe(db,actor,ticket,now)

    if observations == 'delayed-contrary':
        late = reserve()
        assert observe(owner,reserve()) and not observe(other,late)
    elif observations == 'transfer-and-return':
        assert observe(other,reserve()) and observe(owner,reserve())
    for _ in range(3):
        assert observe(owner,reserve())
    raw,code = p.admission()
    if observations == 'transfer-and-return':
        # A new installation code may be issued, but cannot adopt Health while the erase is owed.
        with pytest.raises(MobileError, match='private_storage_unavailable'):
            devices.redeem_link({'code':code, 'credential':raw}, old['credential'], open_source=devices.invocation().open_source)
        with engine.connect() as reg:
            assert source.transfer_pending(reg)
            assert registry.known_code(reg,code,now)['digest'] == registry.digest(code)
        with store.transaction(read_only=True) as db:
            assert db.execute('SELECT id FROM devices WHERE id=?', (old['device_id'],)).fetchone()
        return
    if observations == 'same':
        with paired_writer() as w:
            assert w.adopt(code,raw,old['credential'])['device_id'] == p.device
    else:
        with pytest.raises(MobileError,match='device_unauthorized'), paired_writer() as w:
            w.adopt(code,raw,old['credential'])
        with paired_writer() as w:
            assert registry.known_code(w.reg,code,w.now)['digest'] == registry.digest(code)
            src = w._source()
            assert src.grant is None and src.legacy is None


@pytest.mark.parametrize('end', ['withdraw', 'idle'])
def test_ended_legacy_source_requires_new_signed_consent(phones, end):
    store, add = phones
    old_phone = add('owner','ending-legacy')
    old, _ = legacy_phone(store,old_phone)
    index(store)
    if end == 'withdraw':
        store.revoke(device_id=old['device_id'],notify=False)
    else:
        with store.transaction() as db:
            db.execute('UPDATE devices SET last_seen=? WHERE id=?',('2000-01-01T00:00:00+00:00',old['device_id']))
    new = add('member','fresh').enroll()
    claim = new.claim(new.enqueue())
    assert 'replaces_device_name' not in claim['args']
    with paired_writer() as w:
        assert source.slot(w.reg,w.owner)['kind'] == 'ended_legacy'
    raw, code = old_phone.admission()
    with pytest.raises(MobileError), paired_writer() as w:
        w.adopt(code,raw,old['credential'])
    gid = new.consume(claim,['sleep'],new.approve(claim,['sleep']))
    with paired_writer() as w:
        assert w.recover(new.token,gid)[2]['device_seq'] == 0


def test_private_stage_is_not_publication_and_erase_fences_lost_reply(phones,monkeypatch):
    store, add = phones
    phone = add('member','cut').enroll()
    claim = phone.claim(phone.enqueue())
    approval = phone.approve(claim,['steps'])
    original = tx._live_transaction

    @contextmanager
    def before_main_commit():
        with original() as borrowed:
            yield borrowed
            raise RuntimeError('commit cut')  # private COMMIT returned; registry rolls back

    with monkeypatch.context() as patch:
        patch.setattr(tx,'_live_transaction',before_main_commit)
        with pytest.raises(RuntimeError,match='commit cut'):
            phone.consume(claim,['steps'],approval)
    with store.transaction(read_only=True) as db:
        orphan, applied = db.execute('SELECT id,applied FROM channel_health_proposals').fetchone()
        assert not applied and not db.execute('SELECT 1 FROM devices').fetchone()
    with pytest.raises(MobileError,match='grant_retired'):
        phone.upload(orphan,1,['steps'])
    current = phone.consume(claim,['steps'],approval)  # main commit lands; reply/activation lost
    assert current != orphan
    with store.transaction(read_only=True) as db:
        assert not db.execute('SELECT 1 FROM devices').fetchone()
    with original() as (reg, owner, now, _started):
        fence = source.erase_key(owner.instance)
        reg.execute(state_meta.insert().values(key=fence,value_json='true',
                    updated_at=datetime.fromtimestamp(now,timezone.utc).isoformat()))
    for act in [lambda: phone.consume(claim,['steps'],approval),lambda: phone.upload(current,1,['steps']),phone.enqueue]:
        with pytest.raises(MobileError) as err:
            act()
        assert err.value.status == 503
    with store.transaction(read_only=True) as db:
        assert not db.execute('SELECT 1 FROM devices').fetchone()
    # Model C2's completed erase with the exact grant fenced before lifting its marker.
    with original() as (reg, owner, now, _started):
        link = registry.known_device(reg,phone.token,now)
        c = registry.links.c
        reg.execute(registry.links.update().where(source._link_key(owner,link), c.grant_id == current).values(
            grant_id=None,health_device_id=None,grant_revision=link['grant_revision']+1))
        reg.execute(state_meta.delete().where(state_meta.c.key == fence))
    with pytest.raises(MobileError):
        phone.consume(claim,['steps'],approval)
    with pytest.raises(MobileError,match='grant_retired'):
        phone.upload(current,1,['steps'])
    with store.transaction(read_only=True) as db:
        assert not db.execute('SELECT 1 FROM devices').fetchone()
