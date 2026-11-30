"""Two real stores, signed installation rows and link/consent spends; no fabricated grants."""
import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import secrets

import pytest
from sqlalchemy import select

from core import device_channel_contract as wire, device_channel_release
from core.handlers import devices
from core.handlers.device_health_transaction import live_writer
from core.mobile_health_contract import METRICS, MobileError
from storage import device_channel_registry as registry, device_health_source as sources
from storage import device_request_store as queue, mobile_health_history as history
from storage.db import get_cached_sqlite_engine
from storage.mobile_store import MobileStore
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

    def admission(self, *, rotate=False):
        raw = secrets.token_urlsafe(32)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(raw.encode()).digest()).decode().rstrip('=')
        return raw, devices.issue_link(self.viewer, self.ctx.instance_id, {'challenge': challenge, **(
            {'mode': 'rotate'} if rotate else {})})['code']

    def enroll(self):
        raw, code = self.admission(rotate=self.token is not None)
        self.epoch = devices.redeem_link({'code':code, 'credential':raw}, self.token)['link_epoch']
        self.token = raw
        # C2 wires the pool's manifest admission; its persisted wire shape is already known.
        manifest = wire.manifest(dict(contract=1,app_version='1',os_version='1',timezone='UTC',
                                      capabilities={'health':'available'}))
        with live_writer() as w:
            row = registry.known_device(w.reg,raw,w.now)
            w.reg.execute(registry.links.update().where(registry.links.c.epoch == row['epoch']).values(
                manifest=json.dumps(manifest)))
        return self

    def enqueue(self, op='health.connect', requested=None):
        with live_writer() as w:
            req, _ = w.enqueue(self.ctx.subject,self.device,self.epoch,op,requested,None)
            return req['id'] if req else None

    def claim(self, rid=None):
        with live_writer() as w:
            target = w.prepare_claim_target(self.token)
            claim, = queue.claim(w.private,target,w.now,allow_create=True,exclude=[],request_id=rid,
                                 allowed=lambda req: True)['requests']
            return w.display_connect(self.token,claim) if claim['operation'] == 'health.connect' else claim

    def approve(self, claim, names):
        with live_writer() as w:
            return w.approve(self.ctx,self.viewer,claim['id'],names)['approval']

    def consume(self, claim, names, proof):
        with live_writer() as w:
            return w.consume(self.token,claim['id'],claim['lease_token'],names,proof)['grant_id']

    def setup(self, names):
        claim = self.claim(self.enqueue())
        proof = self.approve(claim,names)
        return claim, proof, self.consume(claim,names,proof)

    def upload(self, gid, seq, names, *, failures=()):
        with live_writer() as w:
            day = datetime.fromtimestamp(w.now,timezone.utc).date().isoformat()
            body = dict(upload_payload(seq=seq,day=day,names=names,empty=True),stream='recent',grant_id=gid)
            body['items'] = [item for item in body['items'] if item['metric'] not in failures]
            body['failures'] = [dict(metric=n,code='internal',at=body['computed_at']) for n in failures]
            return w.upload(self.token,body)

    def acked(self, claim):
        with live_writer() as w:
            return w.recent_acked(self.token,claim['id'],claim['lease_token'])


@pytest.fixture
def phones(install, monkeypatch):
    pair_health_install(install,monkeypatch)
    mock_device_access(monkeypatch,{'owner':('owner','owner'),'member':('viewer','direct')})
    monkeypatch.setattr(device_channel_release,'SHIPS_V1',True)
    store = MobileStore()
    queue.install(store)
    instance = install.remote_access.vibe_cloud.instance_id
    store.retire_other_identities(instance=instance,owner='owner@test.invalid',owner_subject='owner',expected_device=None)

    def add(subject, installation):
        role = 'owner' if subject == 'owner' else 'viewer'
        cookie = login(install,subject,role,installation=installation)
        sid = remote_access.parse_session_identity(install,cookie)['browser_session_id']
        with get_cached_sqlite_engine().connect() as db:
            row = db.execute(select(registry.sessions).where(registry.sessions.c.session_id == sid)).mappings().one()
        ctx = AuthorizationContext(is_remote=True,subject=subject,instance_id=instance,instance_role=role,instance_kind='personal')
        return Phone((row['binding'],subject,role=='owner',sid),row['device_id'],ctx)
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
    with live_writer() as w:
        grant, _, dev = w.recover(b.token,first)
        assert (grant.account,grant.owner,dev['owner_subject']) == ('member','owner','owner')
        assert json.loads(dev['metrics']) == ['steps']
    b.enroll()  # same management epoch; link bearer changes, not consent
    assert b.consume(claim,['steps'],approval) == first
    assert b.upload(first,10,['steps'])['accepted_seq'] == 10
    refresh = b.claim(b.enqueue('health.refresh',['steps']))
    assert not b.acked(refresh)  # ACK from before enqueue
    with live_writer() as w:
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
    a, b = add('owner','alpha').enroll(), add('member','beta').enroll()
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
    assert again['args'] == dict(metrics=list(METRICS),confirmed_metrics=[],replaces_device_name='Work device')
    fresh = b.approve(again,['steps'])
    with pytest.raises(MobileError,match='claim_mismatch'):
        b.consume(cb,['steps'],fresh)
    gb = b.consume(again,['steps'],fresh)
    assert gb != ga and b.upload(gb,1,['steps'])['accepted_seq'] == 1
    with pytest.raises(MobileError,match='grant_retired'):
        a.upload(ga,22,['sleep'])
    with pytest.raises(MobileError):
        a.consume(ca,['sleep'],pa)
    with live_writer() as w:
        assert registry.known_device(w.reg,a.token,w.now)['epoch'] == a.epoch
        _, _, dev = w.recover(b.token,gb)
        assert json.loads(dev['metrics']) == ['steps']
        assert history.progress(w.private, dev['id'])[1] == 0
    with store.transaction(read_only=True) as db:
        assert db.execute('SELECT COUNT(DISTINCT device_id) FROM health_days').fetchone()[0] == 2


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
        with pytest.raises(MobileError), live_writer() as w:
            w.consume(phone.token,claim['id'],lease,names,proof)
    with live_writer() as w:
        assert sources.current(w.reg,w.owner,w.now).grant is None
        code = registry.known_code(w.reg,proof,w.now,kind='consent')
        w.reg.execute(registry.codes.update().where(registry.codes.c.digest == code['digest']).values(expires_at=int(w.now)))
    with pytest.raises(MobileError,match='device_unauthorized'):
        b.consume(claim,['steps'],proof)
    fresh = b.approve(claim,['steps'])
    with live_writer() as w:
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
