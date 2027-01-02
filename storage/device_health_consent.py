"""Transaction primitives for Health under the device link (no route or dispatcher).

The serving layer supplies a *live* owner transaction, not a scheduling proof.
It has already checked the caller/target ACL for command or claim. The private
writer is nested inside the config + registry writer; its proposal commits
first. Subsequent admitted transactions materialize only the main publication.
"""
from __future__ import annotations

import json
import secrets

from sqlalchemy import select

from core import device_channel_contract as wire
from core.mobile_health_authority import require_health_authority
from core.mobile_health_contract import METRICS, MobileError, metrics
from storage import device_channel_registry as registry, device_health_data as data, device_health_source as sources
from storage import device_request_store as queue


_SIGNED_PAGE = object()


def _request(db, link, rid, now, *, lease=_SIGNED_PAGE):
    target = data.target(link)
    req = (queue.require_lease(db,target,rid,lease) if lease is not _SIGNED_PAGE else queue.lookup(
        db,target.epoch,rid,instance=target.instance,subject=target.subject,device_id=target.device_id))
    if req['operation'] != 'health.connect':
        raise MobileError('claim_mismatch', 409)
    if req['created'] > now:
        raise MobileError('instance_eligibility_unavailable', 503)
    if req['state'] not in queue.PENDING or now >= req['deadline']:
        raise MobileError('request_terminal', 409)
    if not req['lease_token']:
        # A signed page on a previously shown, since invalidated offer needs
        # the same reclaim signal as a stale decision before materialization.
        if data.attempt(db,req)['displayed'] is not None:
            raise MobileError('source_changed', 409)
        raise MobileError('claim_mismatch', 409)
    return req


def _key(owner, link, req, names):
    return sources.fingerprint(owner.subject, owner.binding, owner.instance, owner.pairing_epoch, link['subject'],
                               link['device_id'], link['epoch'], req['id'], req['generation'],req['lease_token'], names)


def _names(presented):
    return sorted(metrics(presented))


def check_issued(code, now):
    # SQLite will compare a damaged TEXT expiry greater than a number. A
    # malformed or future-issued lifetime cannot be a live authority window.
    expiry = code['expires_at']
    if type(expiry) is not int or expiry > int(now) + 120:
        raise MobileError('registry_unavailable', 503)
    if expiry <= now:
        raise MobileError('device_unauthorized', 401)


def _known(reg, owner, link, proof, now):
    digest = registry.digest(proof)
    saved = sources.slot(reg,owner,link['subject'])
    if saved and saved.get('replay') and saved['replay'][0] == digest:
        g = saved['grant']
        if (g['account'],g['device'],g['epoch']) == (link['subject'],link['device_id'],link['epoch']):
            return None, saved['replay'][1]
    code = registry.known_code(reg,proof,now,kind='consent')
    check_issued(code, now)
    if (code['binding'],code['subject'],code['device_id'],code['instance_id'],code['pairing_epoch']) != (
            owner.binding,link['subject'],link['device_id'],owner.instance,owner.pairing_epoch):
        raise MobileError('device_unauthorized', 401)
    exact, = registry.read_links(reg,registry.links.c.credential_hash == link['credential_hash'],now,
                                 expected_epoch=code['epoch'])
    if exact['link_state'] == 'indeterminate':
        raise MobileError('instance_eligibility_unavailable', 503)
    if exact['link_state'] != 'usable':
        raise MobileError('device_unauthorized', 401)
    return code, None


def precheck_consent(reg, token, approval, now):
    """Local, value-free admission before I/O. Never authorize from this read."""
    link = registry.known_device(reg,token,now)
    c = registry.observations.c
    owner = reg.scalar(select(c.subject).where(c.binding == link['binding'],c.instance_id == link['instance_id'],
                                               c.pairing_epoch == link['pairing_epoch']))
    if not owner:
        raise MobileError('instance_eligibility_unavailable', 503)
    _known(reg,registry.Owner(link['binding'],link['instance_id'],owner,link['pairing_epoch']),link,approval,now)


class _HealthWriter:
    """Borrow the serving transaction. Nothing here opens a store or makes a GET."""

    def __init__(self, reg, private, store, owner, now, *, source=None):
        sources.admit(reg,owner)
        if source is not None:
            from storage.device_health_partition import split
            from storage.device_health_retirement import _queue_id
            split(reg, private, _queue_id(reg))
        if source is None and not store.read_owner_settled(private,owner.subject):
            raise MobileError('instance_eligibility_unavailable', 503)
        self.reg, self.private, self.store, self.owner, self.now = reg, private, store, owner, now
        self.paired_source = source
        self.published = self.work_changed = self.consumed_consent = False
        self.delivery_deadline = self.service_link = None

    def _changed(self):
        self.work_changed = True

    def _check_unpublished(self):
        if self.published:
            raise RuntimeError('finish the publication transaction before reading its grant')

    def _source(self, account=None):
        self._check_unpublished()
        src = sources.current(self.reg,self.owner,self.now,account)
        if account is not None and account != self.owner.subject:
            return src
        if src.legacy:
            if sources.legacy_device(self.reg,self.private,self.owner,src.legacy,self.now,allow_ended=True,
                                     source=self.paired_source) is None:
                return sources.end_legacy(self.reg,self.owner,src.legacy,self.now)
        elif self.paired_source is not None:
            from storage.device_health_selection import local_source
            return local_source(self.reg,self.private,self.owner,src,self.now)
        elif src.stamp == 'initial' and self.store.active_device(self.private) is not None:
            # A surviving pre-channel enrollment is not permission to replace
            # it. Cutover must establish its provenance first.
            raise MobileError('instance_eligibility_unavailable', 503, details={'reason':'legacy_owner_unproven'})
        return src

    def _native(self, token):
        link = registry.known_device(self.reg,token,self.now)
        registry.require_pairing(link,self.owner)
        sources.validate_grant_fields(link)
        return link

    def _same(self, src, link):
        return src.grant is not None and (link['subject'],link['device_id'],link['epoch']) == (
            src.grant.account,src.grant.device,src.grant.epoch)

    def _active(self, src):
        return data.activate(self.private, src.grant, src.link, self.now, on_applied=self._changed, source=self.paired_source) if src.grant else None

    def _reconcile_displacement(self, link):
        self._check_unpublished()
        target = data.target(link)
        if sources.take_displacement(self.reg,self.owner,link):
            data.reconcile_connects(self.private,target,self.now,confirmed=[],seq_floor=0)
            self._changed()
        return target

    def enqueue(self, account, device, epoch, operation, requested, session, *, reuse_open=False, eligible=None, **kwargs):
        """Caller selected the exact account and link. Freeze its sequence in the enqueue commit."""
        link = sources.scoped_link(self.reg,self.owner,account,device,self.now,epoch=epoch)
        if not link or link['link_state'] != 'usable':
            raise MobileError('device_unavailable', 409)
        manifest = data.stored_manifest(link)
        if manifest.get('capabilities',{}).get('health') != 'available':
            raise MobileError('device_unavailable', 409)
        data.install(self.private)
        src = self._source(account)
        current = self._active(src)
        mine = self._same(src,link)
        confirmed = metrics(json.loads(current['metrics'])) if mine else []
        if operation not in wire.HEALTH:
            raise MobileError('invalid_operation')
        args = wire.health_args(operation, {} if requested is None else {'metrics':requested}, confirmed)
        if operation == 'health.connect' and not args['metrics']:
            # Consent without evidence needs a refresh, not another permission sheet.
            if data.previously_synced(self.private, src.grant, confirmed):
                return None, False
            operation, args = 'health.refresh', wire.health_args('health.refresh',{},confirmed)
        target = self._reconcile_displacement(link)
        if reuse_open and session is None and operation in wire.HEALTH:
            queue.expire(self.private, target, self.now, health_only=True)
            needed = set(args.get('metrics', ()))
            for existing in queue.pending_health_at_revision(self.private, target, operation, target.grant_revision):
                existing_metrics = set(json.loads(existing['args']).get('metrics', ()))
                if needed.issubset(existing_metrics) and (eligible is None or eligible(link, existing)):
                    return existing, False
        req, created = queue.create(self.private,target,operation,args,session,self.now,**kwargs)
        if created:
            self._changed()
            data.remember(self.private,req,src.grant if mine else None,current if mine else None)
        return req, created

    def prepare_claim_target(self, token):
        """Reconcile this phone's committed grant before the queue filters by revision.

        Call under live Health admission, on the same writers as claim selection.
        An ungranted phone can still receive a connect; it cannot activate another
        phone's proposal. The queue's ACL and revision checks remain unchanged.
        """
        link = self._native(token)
        if link['grant_id'] is not None:
            self._recover_link(link, link['grant_id'])
        return self._reconcile_displacement(link)

    def reconcile_work(self, link):
        """Recovery can apply a published grant, but cannot claim native contact."""
        if link['grant_id'] is not None:
            grant = sources.exact(self.reg, self.owner, link, link['grant_id'], self.now)
            data.activate(self.private, grant, link, self.now, on_applied=self._changed, source=self.paired_source)
        return self._reconcile_displacement(link)

    def display_connect(self, token, claim):
        """Bind source+lease at claim disclosure, not later at page approval."""
        link = self._native(token)
        req = _request(self.private,link,claim['id'],self.now,lease=claim['lease_token'])
        src = self._source(link['subject'])
        lease, display_id = data.display(self.private,req,src.stamp)
        args = json.loads(req['args'])
        name = sources.replacement_name(self.reg, self.owner, src, link)
        if name is not None:
            args['replaces_device_name'] = name
        if link['subject'] != self.owner.subject:
            # Somebody else's Avibe: only an App that says who else can read it may show this. One that does not
            # know the argument leaves the claim alone.
            args['notice'] = wire.HEALTH_NOTICE
        return {**claim,'args':args,'lease_token':lease,'display_id':display_id}

    def _scope(self, src, link, req, names):
        attempt = data.attempt(self.private,req)
        if attempt['displayed'] != src.stamp:
            raise MobileError('source_changed', 409)
        if attempt['display_lease'] != req['lease_token'] or req['grant_revision'] != link['grant_revision']:
            raise MobileError('claim_mismatch', 409)
        current = self._active(src)
        existing = metrics(json.loads(current['metrics'])) if self._same(src,link) else []
        args = json.loads(req['args'])
        if (set(existing) != set(args['confirmed_metrics']) or not set(names) <= set(args['metrics'])-set(existing)):
            raise MobileError('unsupported_metric')
        intent = _key(self.owner,link,req,names)
        return sources.fingerprint(intent,src.stamp,link['grant_revision']), intent, existing

    def approve(self, context, viewer, rid, additions, display_id):
        require_health_authority(context)
        # Only the page's signed Session/installation; neither an Agent's local
        # authority nor a bearer can manufacture this admission.
        if (not viewer or not context.is_remote or viewer[0] != self.owner.binding or
                context.instance_id != self.owner.instance or context.subject != viewer[1] or not viewer[3]):
            raise MobileError('instance_not_eligible', 403)
        sid = viewer[3]
        issuer = registry.issuer(self.reg,self.owner.binding,context.subject,sid,self.now)
        link = sources.scoped_link(self.reg,self.owner,context.subject,issuer['device_id'],self.now)
        if not link or link['link_state'] != 'usable':
            raise MobileError('instance_not_eligible', 403)
        if not registry.usable_epoch(display_id):
            raise MobileError('invalid_payload')
        req = _request(self.private,link,rid,self.now)
        src = self._source(link['subject'])
        if not secrets.compare_digest(display_id,data.display_id(rid,req['lease_token'],src.stamp)):
            raise MobileError('source_changed', 409)
        digest, _, _ = self._scope(src,link,req,_names(additions))
        return registry.issue(self.reg,self.owner,context.subject,sid,int(self.now),consent=(rid,digest))

    def consume(self, token, rid, lease, additions, approval):
        link = self._native(token)
        code, replay = _known(self.reg,self.owner,link,approval,self.now)
        if not replay:
            issuer = registry.issuer(self.reg,self.owner.binding,link['subject'],code['issuer_sid'],self.now)
            if issuer['device_id'] != link['device_id'] or code['request_id'] != rid:
                raise MobileError('device_unauthorized', 401)
            if code['challenge'] == 'superseded':
                # Refuse this exact signed decision even after its lease was
                # invalidated. Never accept current work through this branch.
                raise MobileError('source_changed', 409)
        req = _request(self.private,link,rid,self.now,lease=lease)
        src = self._source(link['subject'])
        names = _names(additions)
        if replay:
            if not self._same(src,link) or not secrets.compare_digest(replay,_key(self.owner,link,req,names)):
                raise MobileError('claim_mismatch', 409)
            self._recover_link(link,src.grant.id)
            return {'grant_id':src.grant.id}
        scope, intent, existing = self._scope(src,link,req,names)
        if code['challenge'] is not None or type(code['grant_revision']) is not int or not sources.valid_digest(code['scope_digest']):
            raise MobileError('registry_unavailable', 503)
        if code['grant_revision'] != link['grant_revision'] or not secrets.compare_digest(code['scope_digest'],scope):
            raise MobileError('device_unauthorized', 401)
        mine = self._same(src,link)
        if mine:
            data.touch_source(self.private,src.grant,self.now,source=self.paired_source)
        grant = sources.new_grant(self.owner,link,src.grant.mobile if mine else None)
        grant = data.stage(self.private,grant,[n for n in METRICS if n in set(names+existing)],previous=src.prior_mobile,
                   mode='expand' if mine else 'new',request=rid)
        registry._consume(self.reg,code)
        sources.publish(self.reg,self.owner,link,src,grant,self.now,replay=[registry.digest(approval),intent])
        self.published = True
        self.consumed_consent = grant.account
        return {'grant_id':grant.id}

    def adopt(self, code, candidate, old_token):
        record, candidate_digest = registry.precheck_redeem(self.reg,code,candidate,old_token,self.now,adoption=True)
        check_issued(record, self.now)
        src = self._source()
        if (not src.legacy or record['prior_digest'] is not None or record['epoch'] is not None or
                (src.legacy['account'],src.legacy['device'],src.legacy['digest']) != (
                record['subject'],record['device_id'],registry.digest(old_token))):
            raise MobileError('device_unauthorized', 401)
        old = sources.legacy_device(self.reg,self.private,self.owner,src.legacy,self.now,source=self.paired_source)
        result = registry._install_link(
            self.reg, self.owner, record, candidate_digest, int(self.now),
        )
        link = self._native(candidate)
        grant = sources.new_grant(self.owner,link,old['id'])
        data.touch_source(self.private,grant,self.now,source=self.paired_source)  # actual legacy credential, not a service-side observation
        data.install(self.private)
        grant = data.stage(self.private,grant,data.stored_metrics(old['metrics']),previous=old['id'],mode='adopt')
        sources.publish(self.reg,self.owner,link,src,grant,self.now)
        self.published = True
        return result

    def _recover_link(self, link, grant_id):
        """Native traffic only; service reads/enqueue use _active without a heartbeat."""
        self._check_unpublished()
        grant = sources.exact(self.reg,self.owner,link,grant_id,self.now)
        device = data.activate(self.private,grant,link,self.now,on_applied=self._changed, source=self.paired_source)
        data.touch_source(self.private,grant,self.now,source=self.paired_source)
        match = sources._link_key(self.owner,link) & (registry.links.c.grant_id == grant.id)
        if self.reg.execute(registry.links.update().where(match).values(last_seen=int(self.now))).rowcount != 1:
            raise MobileError('source_changed', 409)
        return grant, link, device

    def recover(self, token, grant_id):
        return self._recover_link(self._native(token),grant_id)

    def upload(self, token, envelope):
        if not isinstance(envelope, dict):
            raise MobileError('invalid_payload')
        grant, link, device = self.recover(token,envelope.get('grant_id'))
        payload = {k:v for k,v in envelope.items() if k != 'grant_id'}
        ack = self.store.upload(dict(device),payload,_writer=self.private)
        data.note_recent(self.private,grant,link,payload,self.now)
        return {**ack,'grant_id':grant.id}

    def recent_acked(self, token, rid, lease):
        return bool(self.recent_scope(token, rid, lease))

    def recent_scope(self, token, rid, lease):
        """Scope covered by one accepted recent window, or no success evidence."""
        link = self._native(token)
        if link['grant_id'] is None:
            return None
        grant, _, device = self._recover_link(link,link['grant_id'])
        req = queue.require_lease(self.private,data.target(link),rid,lease)
        if req['created'] > self.now:
            raise MobileError('instance_eligibility_unavailable', 503)
        return (req['operation'] in {'health.connect','health.refresh'} and req['state'] in queue.PENDING and
                req['grant_revision'] == grant.revision and self.now < req['deadline'] and
                data.covered_metrics(self.private,req,grant,device))
