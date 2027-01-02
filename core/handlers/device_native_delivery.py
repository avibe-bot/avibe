"""Native proof selection. The first snapshot is a hint, never an admitted response."""
from dataclasses import dataclass
import json

from core import device_channel_contract as wire
from core.handlers import device_schedule as schedule, devices
from core.handlers.device_health_transaction import live_writer
from core.mobile_health_contract import MobileError
from storage.device_legacy_provider import serving_resolver
from storage import device_channel_registry as links, device_health_data as health, device_request_store as queue
from storage.device_health_access import link_closed


@dataclass(frozen=True)
class Hint:
    incarnation: str
    target: tuple
    id: str
    operation: str

    def matches(self, registry, target, req):
        return (self.incarnation == schedule._incarnation(registry) and self.target == target.work_scope
                and (self.id, self.operation) == (req['id'], req['operation']))


def _eligible(db, row, req):
    if req['operation'] in wire.SCHEDULE:
        return schedule._schedule_allowed(db, row, req)
    return (health.stored_manifest(row).get('capabilities', {}).get('health') == 'available'
            and (req['operation'] == 'health.connect' or row['grant_id'] is not None)
            and schedule._target_can_read(db, row, req['session_id']))


def mixed_head(db, private, row, target, now, rows, *, exact=False, reconciled=False):
    organization = devices.V2Config.load().remote_access.vibe_cloud.instance_kind == 'organization'
    closed = None
    for req in rows:
        if req['operation'] in wire.SCHEDULE and not req['lease_token'] and req['deadline'] <= now:
            continue  # B would expire this row before selection. Only its writer may actually do so.
        if req['operation'] in wire.HEALTH:
            if closed is None:
                closed = organization or link_closed(db, row)
            if closed:
                continue  # don't send a schedule poll through a forbidden Health recovery
            if not reconciled and (exact or req['deadline'] <= now):
                return req  # needs a live decision, not a disclosure
            if req['grant_revision'] != target.grant_revision:
                if (reconciled or req['operation'] == 'health.refresh' or req['grant_revision'] + 1 != target.grant_revision
                        or health.attempt(private, req)['grant_id'] is not None):
                    continue
        if _eligible(db, row, req):
            return req
    return None


def hint(token, *, request_id=None, claim=None, open_source=None, on_link=None):
    devices._enabled()
    with devices._preflight_read() as db:
        now = schedule.time.time()
        row = links.known_device(db, token, now)
        if on_link is not None:
            on_link(row)
        marker = schedule._incarnation(db)
        if marker is None:
            return None
        target = schedule._target(row)
        from storage.device_health_retirement import paired
        with queue.snapshot(marker, source=paired(db, serving_resolver(open_source))) as private:
            if claim is None:
                req = queue.find_request(private, request_id, **queue._scope(target))
            else:
                req = mixed_head(db, private, row, target, now, queue.candidates(private, target, **claim),
                                 exact=claim.get('request_id') is not None)
                if (req is None and not claim.get('request_id')
                        and devices.V2Config.load().remote_access.vibe_cloud.instance_kind != 'organization'):
                    # A parked poll also wakes on excluded leased Health work's expiry.
                    req = queue.due_health(private, target, now)
                    if req and link_closed(db, row):
                        req = None
            if req is not None:
                return Hint(marker, target.work_scope, req['id'], req['operation'])


def health_scan(token, options, selected, *, detached, poll, until, open_source=None):
    with live_writer(token=token, attachment=detached, open_source=open_source, new_health_work=True) as w:
        row = w._native(token)
        if schedule._superseded(poll, row):
            return {'requests': []}, None
        target = w.prepare_claim_target(token)
        if queue.expire(w.private, target, w.now, health_only=True):
            w.work_changed = True
        reply = queue.claim(w.private, target, w.now, **options, health_only=True,
                            select_head=lambda rows: mixed_head(w.reg, w.private, row, target, w.now, rows, reconciled=True),
                            allowed=lambda req: selected.matches(w.reg, target, req))
        if reply['requests']:
            claim, = reply['requests']
            current = queue.require_lease(w.private, target, claim['id'], claim['lease_token'])
            w.delivery_deadline = current['deadline']  # leased Health also expires
            if current['operation'] == 'health.connect':
                reply['requests'][0] = w.display_connect(token, claim)
        return schedule._scan_reply(w.reg, w.private, w.now, reply, detached, poll, until)


def health_status_update(token, data, selected, *, progress, open_source=None):
    with live_writer(token=token, open_source=open_source) as w:
        row = w._native(token)
        target = schedule._target(row)
        if progress:
            req = queue.require_lease(w.private, target, data['id'], data['lease_token'])
        else:
            req = queue.lookup(w.private, request_id=data['id'], **queue._scope(target))
        if not selected.matches(w.reg, target, req):
            raise MobileError('instance_eligibility_unavailable', 503)
        if not progress:
            # Reconciliation below can reoffer or end this row but has not committed yet.
            queue.require_result_lease(req, data)
        if not progress and req['receipt'] is not None:
            saved = json.loads(req['receipt'])
            args = json.loads(req['args'])
            approved = list(saved['result']['metrics']) if saved['outcome'] == 'succeeded' else None
            if approved is None and req['operation'] == 'health.connect' and data['receipt']['outcome'] == 'succeeded':
                approved = health.applied_additions(w.private, req, args)
            wire.health_outcome(req, args, data['receipt'], recent_acked=True, approved=approved,
                                settled=approved is None)
            queue.check_settlement(req, data['receipt'])
            return {'state': req['state']}
        if req['state'] in queue.PENDING:
            target = w.prepare_claim_target(token)  # publication may have advanced revision or reoffered the lease
            req = queue.require_lease(w.private, target, data['id'], data['lease_token'])
        if req['state'] in queue.PENDING and req['deadline'] <= w.now:
            queue._end(w.private, req, 'expired', 'deadline_elapsed', w.now)
            w.work_changed = True
            return {'state': 'expired'}
        if req['state'] in queue.PENDING:
            if (req['grant_revision'] != target.grant_revision or
                    (req['operation'] == 'health.refresh' and not row['grant_id'])):
                raise MobileError('grant_retired', 409)
            w.delivery_deadline = req['deadline']
        if progress:
            if req['state'] == 'waiting_for_device':
                queue.update_request(w.private, req, "state='waiting_for_user'")
                return {'state': 'waiting_for_user'}
            return {'state': req['state']}
        receipt = data['receipt']
        queue.check_settlement(req, receipt)
        scope = None
        if receipt.get('outcome') == 'succeeded':
            scope = w.recent_scope(token, req['id'], req['lease_token'])
            if not scope:
                raise MobileError('incomplete_window', 409)
        receipt, state, reason = wire.health_outcome(req, json.loads(req['args']), receipt, recent_acked=bool(scope),
                                                   approved=scope)
        w.work_changed = True
        return queue.settle(w.private, req, receipt=receipt, state=state, reason=reason, now=w.now)
