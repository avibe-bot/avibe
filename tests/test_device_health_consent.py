"""Two real stores, signed installation rows and link/consent spends; no fabricated grants."""
import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import secrets

import pytest
from sqlalchemy import select

from core import device_channel_contract as wire
from core.handlers import device_schedule, devices
from core.handlers.device_health_transaction import live_writer
from core.mobile_health_contract import METRICS, MobileError
from storage import device_channel_registry as registry, device_health_source as sources
from storage import device_request_store as queue, mobile_health_history as history
from storage.db import get_cached_sqlite_engine
from storage.models import state_meta
from tests.test_device_health_cleanup import install, pair_health_install  # noqa: F401
from tests.test_instance_device_registry import login, mock_device_access
from tests.test_mobile_health import upload_payload
from vibe import remote_access
from vibe.authorization import AuthorizationContext


@dataclass
class Phone:
    viewer: tuple
    device: str
    ctx: AuthorizationContext
    token: str | None = None
    epoch: str | None = None
    paired: bool = False

    def writer(self):
        if self.paired:
            from storage.device_cutover import open_paired_source
            return live_writer(open_source=open_paired_source)
        return live_writer()

    def admission(self, *, rotate=False):
        raw = secrets.token_urlsafe(32)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(raw.encode()).digest()).decode().rstrip('=')
        options = {'open_source': devices.invocation().open_source} if self.paired else {}
        return raw, devices.issue_link(self.viewer, self.ctx.instance_id, {'challenge': challenge, **(
            {'mode': 'rotate'} if rotate else {})}, **options)['code']

    def enroll(self):
        raw, code = self.admission(rotate=self.token is not None)
        options = {'open_source': devices.invocation().open_source} if self.paired else {}
        self.epoch = devices.redeem_link({'code':code, 'credential':raw}, self.token, **options)['link_epoch']
        self.token = raw
        # C2 wires the pool's manifest admission; its persisted wire shape is already known.
        manifest = wire.manifest(dict(contract=1,app_version='1',os_version='1',timezone='UTC',
                                      capabilities={'health':'available'}))
        devices.report_manifest(self.token, manifest, **options)
        return self

    def enqueue(self, op='health.connect', requested=None, *, session=None):
        with self.writer() as w:
            req, _ = w.enqueue(self.ctx.subject,self.device,self.epoch,op,requested,session)
            return req['id'] if req else None

    def claim(self, rid=None, *, exclude=()):
        with self.writer() as w:
            target = w.prepare_claim_target(self.token)
            claim, = queue.claim(w.private,target,w.now,allow_create=True,exclude=exclude,request_id=rid,
                                 allowed=lambda req: True)['requests']
            return w.display_connect(self.token,claim) if claim['operation'] == 'health.connect' else claim

    def approve(self, claim, names):
        with self.writer() as w:
            return w.approve(self.ctx,self.viewer,claim['id'],names,claim.get('display_id'))['approval']

    def consume(self, claim, names, proof):
        with self.writer() as w:
            return w.consume(self.token,claim['id'],claim['lease_token'],names,proof)['grant_id']

    def setup(self, names):
        claim = self.claim(self.enqueue())
        proof = self.approve(claim,names)
        return claim, proof, self.consume(claim,names,proof)

    def upload(self, gid, seq, names, *, failures=()):
        with self.writer() as w:
            day = datetime.fromtimestamp(w.now,timezone.utc).date().isoformat()
            body = dict(upload_payload(seq=seq,day=day,names=names,empty=True),stream='recent',grant_id=gid)
            body['items'] = [item for item in body['items'] if item['metric'] not in failures]
            body['failures'] = [dict(metric=n,code='internal',at=body['computed_at']) for n in failures]
            return w.upload(self.token,body)

    def acked(self, claim):
        with self.writer() as w:
            return w.recent_acked(self.token,claim['id'],claim['lease_token'])


@pytest.fixture
def phones(install, monkeypatch, prepare_moved_device):
    moved = prepare_moved_device('empty-file', configure=lambda: install)
    # Binding reconciliation writes the registry; the candidate can only do it
    # after the service has migrated the released home to its installed head.
    pair_health_install(install, monkeypatch)
    mock_device_access(monkeypatch,{'owner':('owner','owner'),'member':('viewer','direct')})
    from core.handlers.device_health_service import _prepare
    instance = install.remote_access.vibe_cloud.instance_id
    with devices._live_transaction() as (reg, owner, _, _):
        selected = devices.invocation().open_source(reg)
        assert selected == moved
        store = _prepare(reg, owner, create=True, source=selected)
    store.retire_other_identities(instance=instance,owner='owner@test.invalid',owner_subject='owner',expected_device=None)

    def add(subject, installation):
        role = 'owner' if subject == 'owner' else 'viewer'
        cookie = login(install,subject,role,installation=installation)
        sid = remote_access.parse_session_identity(install,cookie)['browser_session_id']
        with get_cached_sqlite_engine().connect() as db:
            row = db.execute(select(registry.sessions).where(registry.sessions.c.session_id == sid)).mappings().one()
        ctx = AuthorizationContext(is_remote=True,subject=subject,instance_id=instance,instance_role=role,instance_kind='personal',
                                   instance_access_source='owner' if role == 'owner' else 'email')
        return Phone((row['binding'],subject,role=='owner',sid),row['device_id'],ctx,paired=True)
    return store, add


@pytest.mark.parametrize('exact', [True, False], ids=['by-id', 'next-pending'])
def test_first_poll_after_publication_recovers_the_exact_leased_request(phones, exact):
    store, add = phones
    p = add('member','lost-reply').enroll()
    original, proof, gid = p.setup(['steps'])
    with store.transaction(read_only=True) as db:
        assert db.execute('SELECT applied FROM channel_health_proposals WHERE id=?',(gid,)).fetchone()[0] == 0
    # The first action after the registry commit is a claim, not a consent
    # retry, manifest, ACK check or upload that might materialize the grant.
    recovered = p.claim(original['id'] if exact else None)
    assert recovered == original
    assert p.consume(recovered,['steps'],proof) == gid


@pytest.mark.parametrize('displayed', [False, True], ids=['undisplayed-next', 'displayed-exact'])
def test_publication_reoffers_unapproved_same_phone_connect(phones, displayed):
    store, add = phones
    p = add('member','siblings').enroll()
    winner = p.claim(p.enqueue(session='first'))
    with live_writer(open_source=devices.invocation().open_source) as w:
        before, created = w.enqueue(p.ctx.subject,p.device,p.epoch,'health.connect',None,'second',
                                    waiter=secrets.token_hex(16),waiter_until=w.now+60)
        assert created
        rid = before['id']
    old = p.claim(rid) if displayed else None
    proof = p.approve(winner,['steps'])
    gid = p.consume(winner,['steps'],proof)
    # The poll itself must repair the entire committed transition. No manifest,
    # consent replay, enqueue or upload has observed the publication yet.
    fresh = p.claim(rid if displayed else None,exclude=[winner['lease_token']])
    assert fresh['id'] == rid and fresh['session_id'] == 'second'
    assert fresh['args'] == {**wire.health_args('health.connect',{},['steps']), 'notice': wire.HEALTH_NOTICE}  # a member's
    with store.transaction(read_only=True) as db:
        after = queue.lookup(db,p.epoch,rid)
        for key in ('operation','session_id','created','deadline','callback_run','continuation','waiter','waiter_until'):
            assert after[key] == before[key]
    assert p.enqueue(session='second') == rid
    assert p.consume(winner,['steps'],proof) == gid
    p.upload(gid,9,['steps'])
    assert p.acked(winner) and not p.acked(fresh)
    new_proof = p.approve(fresh,['sleep'])
    if old:
        assert old['lease_token'] != fresh['lease_token']
        with pytest.raises(MobileError,match='claim_mismatch'):
            p.consume(old,['sleep'],new_proof)
    waiting = p.claim(p.enqueue(session='third'))
    expanded = p.consume(fresh,['sleep'],new_proof)
    third = p.claim(waiting['id'])
    assert third['lease_token'] != waiting['lease_token']
    assert third['args'] == {**wire.health_args('health.connect',{},['steps','sleep']), 'notice': wire.HEALTH_NOTICE}
    p.upload(expanded,10,['sleep'])
    assert p.acked(fresh) and not p.acked(third) and not p.acked(winner)


def test_published_sibling_refuses_stale_sheet_after_another_observer_recovers(phones):
    _, add = phones
    p = add('member','same-install').enroll()
    second_page = add('member','same-install')  # independent signed proof slot on this phone
    assert second_page.device == p.device and second_page.viewer[3] != p.viewer[3]
    winner = p.claim(p.enqueue(session='first'))
    other = p.claim(p.enqueue(session='second'))
    stale = second_page.approve(other,['sleep'])
    gid = p.consume(winner,['steps'],p.approve(winner,['steps']))
    with live_writer(open_source=devices.invocation().open_source) as w:
        w.recover(p.token,gid)
    with pytest.raises(MobileError,match='source_changed'):
        second_page.approve(other,['sleep'])
    with pytest.raises(MobileError,match='source_changed'):
        p.consume(other,['sleep'],stale)
    new = p.claim(other['id'])
    with pytest.raises(MobileError,match='source_changed'):
        p.consume(new,['sleep'],stale)
    fresh = second_page.approve(new,['sleep'])
    assert new['display_id'] != other['display_id'] and registry.usable_epoch(new['display_id'])
    assert p.claim(new['id'])['display_id'] == new['display_id']
    # A delayed page call must not replace the outstanding approval on the same SID.
    with pytest.raises(MobileError,match='source_changed'):
        second_page.approve(other,['sleep'])
    for bad in (None, '', 'F'*32):
        with pytest.raises(MobileError,match='invalid_payload'):
            second_page.approve({**new,'display_id':bad},['sleep'])
    assert p.consume(new,['sleep'],fresh) != gid


def test_fully_covered_sibling_cancels_without_receipt_or_operation_change(phones):
    store, add = phones
    p = add('member','covered').enroll()
    winner = p.claim(p.enqueue(session='first'))
    with live_writer(open_source=devices.invocation().open_source) as w:
        before, _ = w.enqueue(p.ctx.subject,p.device,p.epoch,'health.connect',None,'second',
                              waiter=secrets.token_hex(16),waiter_until=w.now+60)
    old = p.claim(before['id'])
    names = list(METRICS)
    proof = p.approve(winner,names)
    gid = p.consume(winner,names,proof)
    with live_writer(open_source=devices.invocation().open_source) as w:
        target = w.prepare_claim_target(p.token)
        assert not queue.claim(w.private,target,w.now,allow_create=True,exclude=[],request_id=old['id'],
                               allowed=lambda req: True)['requests']
    with store.transaction(read_only=True) as db:
        row = queue.lookup(db,p.epoch,old['id'])
        assert wire.callback_facts(row) == dict(id=old['id'],operation='health.connect',state='canceled',
                                               reason='already_connected')
        for key in ('operation','session_id','deadline','callback_run','continuation','waiter','waiter_until'):
            assert row[key] == before[key]
        assert row['receipt'] is row['dedup'] is None
        assert 'reason' not in wire.callback_facts({**dict(row),'operation':'alarm.create'})
    assert not p.acked(old) and p.consume(winner,names,proof) == gid
    refresh = p.claim(p.enqueue(session='second'))
    base_keys = {'id','operation','item_id','instance_id','device_id','link_epoch','session_id','generation',
                 'lease_token','deadline_at','lease_expires_at','args'}
    assert set(refresh) == base_keys and set(winner) == base_keys | {'display_id'}
    assert refresh['id'] != old['id'] and refresh['operation'] == 'health.refresh'
    p.upload(gid,1,names)
    assert p.acked(winner) and p.acked(refresh) and not p.acked(old)
    assert p.enqueue(session='second') is None


def test_partial_connect_requires_one_ack_of_the_approved_additions(phones):
    _, add = phones
    p = add('member','partial-scope').enroll()
    initial, _, first = p.setup(['steps'])
    p.upload(first,1,['steps'])
    assert p.acked(initial)

    expand = p.claim(p.enqueue())
    assert expand['args']['confirmed_metrics'] == ['steps']
    p.upload(first,2,['steps'])
    assert not p.acked(expand)  # not yet approved, even with a post-enqueue ACK
    additions = ['sleep','hrv']
    second = p.consume(expand,additions,p.approve(expand,additions))
    p.upload(second,3,['steps'])
    p.upload(second,4,['sleep'])
    p.upload(second,5,['hrv'])
    assert not p.acked(expand)  # neither the previous scope nor two partial ACKs
    p.upload(second,6,additions)
    assert p.acked(expand)  # unapproved offers are not required


def test_member_approval_replay_rotation_expansion_and_recent_evidence(phones):
    _, add = phones
    b = add('member','one').enroll()
    claim, approval, first = b.setup(['steps'])
    assert registry.usable_epoch(first) and b.consume(claim,['steps'],approval) == first
    recovered = b.claim(claim['id'])
    assert recovered['lease_token'] == claim['lease_token']
    assert b.consume(recovered,['steps'],approval) == first
    with live_writer(open_source=devices.invocation().open_source) as w:
        grant, _, dev = w.recover(b.token,first)
        assert (grant.account, grant.owner, dev['id']) == ('member', 'owner', grant.mobile)
        # The paired private transaction is not an owner identity authority.
        assert 'owner_subject' not in dev.keys()
        assert json.loads(dev['metrics']) == ['steps']
    b.enroll()  # same management epoch; link bearer changes, not consent
    assert b.consume(claim,['steps'],approval) == first
    assert b.upload(first,10,['steps'])['accepted_seq'] == 10
    refresh = b.claim(b.enqueue('health.refresh',['steps']))
    assert not b.acked(refresh)  # ACK from before enqueue
    with live_writer(open_source=devices.invocation().open_source) as w:
        w.upload(b.token,dict(grant_id=first,stream='history',device_seq=99,metrics=['steps'],complete=True))
    assert not b.acked(refresh)
    b.upload(first,11,['steps'],failures=['steps'])
    assert not b.acked(refresh)
    b.upload(first,12,['steps'])
    assert b.acked(refresh)
    expand, _, second = b.setup([m for m in METRICS if m != 'steps'])
    assert second != first and expand['args']['confirmed_metrics'] == ['steps']
    with pytest.raises(MobileError,match='grant_retired'):
        b.upload(first,13,['steps'])
    assert not b.acked(refresh)
    assert not b.acked(expand)
    assert b.claim(b.enqueue())['operation'] == 'health.refresh'
    b.upload(second,13,METRICS)
    assert b.acked(expand) and b.enqueue() is None


def test_racing_sheets_require_new_display_and_keep_old_days_and_links(phones):
    store, add = phones
    a, b = add('member','alpha').enroll(), add('member','beta').enroll()
    ca, cb = a.claim(a.enqueue()), b.claim(b.enqueue())
    pa, pb = a.approve(ca,['sleep']), b.approve(cb,['steps'])
    ga = a.consume(ca,['sleep'],pa)
    a.upload(ga,21,['sleep'])
    with pytest.raises(MobileError,match='source_changed'):
        b.approve(cb,['steps'])
    with pytest.raises(MobileError,match='source_changed'):
        b.consume(cb,['steps'],pb)
    again = b.claim(cb['id'])
    assert again['lease_token'] != cb['lease_token']
    assert again['args'] == dict(metrics=list(METRICS),confirmed_metrics=[],replaces_device_name='Work device',notice=2)
    fresh = b.approve(again,['steps'])
    with pytest.raises(MobileError,match='claim_mismatch'):
        b.consume(cb,['steps'],fresh)
    gb = b.consume(again,['steps'],fresh)
    assert gb != ga and b.upload(gb,1,['steps'])['accepted_seq'] == 1
    with pytest.raises(MobileError,match='grant_retired'):
        a.upload(ga,22,['sleep'])
    with pytest.raises(MobileError):
        a.consume(ca,['sleep'],pa)
    with live_writer(open_source=devices.invocation().open_source) as w:
        assert registry.known_device(w.reg,a.token,w.now)['epoch'] == a.epoch
        _, _, dev = w.recover(b.token,gb)
        assert json.loads(dev['metrics']) == ['steps']
        assert history.progress(w.private, dev['id'])[1] == 0
    with store.transaction(read_only=True) as db:
        assert db.execute('SELECT COUNT(DISTINCT device_id) FROM health_days').fetchone()[0] == 2


@pytest.mark.parametrize('by_id', [True, False], ids=['exact-id', 'next-pending'])
def test_displaced_expansion_reclaims_as_new_offer_without_inheriting_approval(phones, by_id):
    store, add = phones
    a, b = add('member','expanding').enroll(), add('member','replacement').enroll()
    first, _, ga = a.setup(['steps'])
    a.upload(ga,21,['steps'])
    refresh = a.claim(a.enqueue('health.refresh',['steps']))
    expansion = a.claim(a.enqueue(session='origin'))
    assert expansion['args']['confirmed_metrics'] == ['steps']
    stale = a.approve(expansion,['sleep'])
    b_claim, _, gb = b.setup(['hrv'])
    with pytest.raises(MobileError, match='source_changed'):
        a.consume(expansion,['sleep'],stale)
    with pytest.raises(MobileError, match='source_changed'):
        a.approve(expansion,['sleep'])

    if by_id:
        # An enqueue may be the first observer of the committed displacement.
        assert a.enqueue(session='origin') == expansion['id']
        with pytest.raises(MobileError):
            a.approve(expansion,['steps'])  # no new lease or display yet
    recovered = a.claim(expansion['id'] if by_id else None)
    assert recovered['id'] == expansion['id'] and recovered['deadline_at'] == expansion['deadline_at']
    assert recovered['lease_token'] != expansion['lease_token']
    assert recovered['args'] == dict(metrics=list(METRICS),confirmed_metrics=[],replaces_device_name='Work device',notice=2)
    assert a.enqueue(session='origin') == recovered['id']  # same continuation, including after redelivery
    with pytest.raises(MobileError):
        a.consume(recovered,['sleep'],stale)
    fresh = a.approve(recovered,['steps'])  # formerly confirmed is now an addition
    with pytest.raises(MobileError, match='claim_mismatch'):
        a.consume(expansion,['steps'],fresh)
    new = a.consume(recovered,['steps'],fresh)
    assert new not in (ga,gb)
    a.upload(new,1,['steps'])
    assert a.acked(recovered) and not a.acked(refresh)
    assert not a.acked(first)
    with store.transaction(read_only=True) as db:
        for old in (first,refresh,b_claim):
            row = db.execute('SELECT lease_token FROM channel_requests WHERE id=?',(old['id'],)).fetchone()
            assert row[0] == old['lease_token']


def test_ungranted_revision_alone_cannot_reopen_a_connect(phones):
    _, add = phones
    p = add('member','withdrawn').enroll()
    _, _, gid = p.setup(['steps'])
    expansion = p.claim(p.enqueue(session='origin'))
    with live_writer(open_source=devices.invocation().open_source) as w:
        _, link, _ = w.recover(p.token,gid)
        # A Health-off fence is not replacement consent, even on the same
        # still-usable link and with its old private enrollment retained.
        w.reg.execute(registry.links.update().where(sources._link_key(w.owner,link),registry.links.c.grant_id == gid)
                      .values(grant_id=None,grant_revision=link['grant_revision']+1))
    with live_writer(open_source=devices.invocation().open_source) as w:
        target = w.prepare_claim_target(p.token)
        assert not queue.claim(w.private,target,w.now,allow_create=True,exclude=[],request_id=expansion['id'],
                               allowed=lambda req: True)['requests']
    assert p.enqueue(session='origin') != expansion['id']


@pytest.mark.parametrize('bad_marker',[None,'{',json.dumps('wrong'),json.dumps('1'*32)])
def test_health_writer_requires_registered_private_queue_before_any_work(phones,bad_marker):
    store,add = phones
    p = add('member','queue-identity').enroll()
    rid = p.enqueue()
    with get_cached_sqlite_engine().begin() as db:
        key = state_meta.c.key == device_schedule._QUEUE_KEY
        if bad_marker is None:
            db.execute(state_meta.delete().where(key))
        else:
            db.execute(state_meta.update().where(key).values(value_json=bad_marker))
    with pytest.raises(MobileError,match='private_storage_unavailable') as err:
        p.claim(rid)
    assert err.value.status == 503
    with store.transaction(read_only=True) as db:
        assert queue.lookup(db,p.epoch,rid)['lease_token'] is None


@pytest.mark.parametrize('epoch,status',[(None,503),('damaged',503),('1'*32,401)])
def test_consent_classifies_saved_epoch_without_spending(phones,epoch,status):
    _, add = phones
    p = add('member','expected-epoch').enroll()
    claim = p.claim(p.enqueue())
    code = p.approve(claim,['steps'])
    key = registry.codes.c.digest == registry.digest(code)
    with get_cached_sqlite_engine().begin() as reg:
        reg.execute(registry.codes.update().where(key).values(epoch=epoch))
    with pytest.raises(MobileError) as err:
        p.consume(claim,['steps'],code)
    assert err.value.status == status
    with get_cached_sqlite_engine().begin() as reg:
        assert reg.execute(registry.codes.update().where(key).values(epoch=p.epoch)).rowcount == 1
    assert registry.usable_epoch(p.consume(claim,['steps'],code))


def test_approval_needs_exact_signed_installation_lease_scope_and_live_window(phones):
    store, add = phones
    b = add('member','target').enroll()
    other = add('owner','other').enroll()
    claim = b.claim(b.enqueue())
    with pytest.raises(MobileError, match='request_not_found'):
        other.approve(claim,['steps'])
    proof = b.approve(claim,['steps'])
    for phone, lease, names in [(other,claim['lease_token'],['steps']),(b,None,['steps']),
                                 (b,secrets.token_urlsafe(32),['steps']),(b,claim['lease_token'],['sleep'])]:
        with pytest.raises(MobileError), live_writer(open_source=devices.invocation().open_source) as w:
            w.consume(phone.token,claim['id'],lease,names,proof)
    with live_writer(open_source=devices.invocation().open_source) as w:
        assert sources.current(w.reg,w.owner,w.now).grant is None
        code = registry.known_code(w.reg,proof,w.now,kind='consent')
        w.reg.execute(registry.codes.update().where(registry.codes.c.digest == code['digest']).values(expires_at=int(w.now)))
    with pytest.raises(MobileError,match='device_unauthorized'):
        b.consume(claim,['steps'],proof)
    fresh = b.approve(claim,['steps'])
    with live_writer(open_source=devices.invocation().open_source) as w:
        w.reg.execute(registry.sessions.update().where(registry.sessions.c.session_id == b.viewer[3]).values(cookie_exp=0))
    with pytest.raises(MobileError,match='instance_not_eligible'):
        b.consume(claim,['steps'],fresh)
    with store.transaction(read_only=True) as db:
        assert not db.execute('SELECT 1 FROM channel_health_proposals').fetchone()


def test_bad_evidence_never_completes_work_or_widens_scope(phones):
    store, add = phones
    p = add('member','evidence').enroll()
    _, _, gid = p.setup(['steps','sleep'])
    req = p.claim(p.enqueue('health.refresh',['steps','sleep']))
    p.upload(gid,1,['steps'])
    p.upload(gid,2,['sleep'])
    assert not p.acked(req)  # no one ACK covered both metrics
    for bad in [None,'',{},gid.upper()]:
        with pytest.raises(MobileError,match='grant_retired'):
            p.upload(bad,3,['steps'])
    with store.transaction() as db:
        db.execute('UPDATE channel_health_recent SET seq=? WHERE grant_id=?',('bad',gid))
    with pytest.raises(MobileError) as err:
        p.acked(req)
    assert err.value.status == 503
    with store.transaction() as db:
        db.execute('UPDATE channel_health_proposals SET metrics=? WHERE id=?',(json.dumps(['steps']),gid))
    with pytest.raises(MobileError) as err:
        p.upload(gid,3,['steps'])
    assert err.value.status == 503
