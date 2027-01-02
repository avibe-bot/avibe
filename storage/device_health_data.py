"""Private half of the channel Health protocol. A proposal is never authority.

All entry points are used under the authoritative registry writer. Only after a
matching main commit can a proposal project its confirmed scope into Health's
released day/sequence tables. Keep the same private file and history frontier.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import secrets
from zoneinfo import ZoneInfo

from core import device_channel_contract as wire
from core.mobile_health_contract import METRICS, MobileError, metrics
from storage import device_request_store as queue


def unavailable():
    return MobileError('private_storage_unavailable', 503)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


@dataclass(frozen=True)
class Grant:
    instance: str
    binding: str
    pairing: str
    owner: str
    account: str
    device: str
    epoch: str
    mobile: str
    revision: int
    id: str
    proposal_digest: str = ''

    @property
    def identity(self):
        return encode(asdict(self))


def install(db):
    # Created only by the release-gated workflow, never by a legacy store open.
    # An existing queue incarnation need not pass through queue.install again.
    queue.install_mixed_queue_objects(db)
    db.execute('''CREATE TABLE IF NOT EXISTS channel_health_proposals (
        id TEXT PRIMARY KEY, identity TEXT NOT NULL, metrics TEXT NOT NULL,
        previous_mobile TEXT, mode TEXT NOT NULL, request_id TEXT, applied INTEGER NOT NULL DEFAULT 0)''')
    db.execute('''CREATE TABLE IF NOT EXISTS channel_health_attempts (
        request TEXT PRIMARY KEY REFERENCES channel_requests(id) ON DELETE CASCADE,
        instance TEXT NOT NULL, account TEXT NOT NULL, device TEXT NOT NULL, epoch TEXT NOT NULL,
        seq_floor INTEGER NOT NULL, grant_id TEXT, displayed TEXT, display_lease TEXT)''')
    db.execute('''CREATE TABLE IF NOT EXISTS channel_health_recent (
        grant_id TEXT NOT NULL, scope INTEGER NOT NULL, seq INTEGER NOT NULL,
        PRIMARY KEY(grant_id,scope))''')


def stored_manifest(link):
    if link['manifest'] is None:
        return {}
    try:
        return wire.manifest(json.loads(link['manifest']))
    except (MobileError, TypeError, ValueError, RecursionError):
        raise MobileError('registry_unavailable', 503) from None


def stored_metrics(raw):
    try:
        return metrics(json.loads(raw))
    except (MobileError, ValueError, TypeError, RecursionError):
        raise unavailable() from None


def _seal(gid, names, previous, mode, request):
    return hashlib.sha256(encode([gid,names,previous,mode,request]).encode()).hexdigest()


def stage(db, grant, confirmed, *, previous, mode, request=None):
    if mode not in {'new', 'expand', 'adopt'}:
        raise unavailable()
    names = metrics(list(confirmed))
    grant = replace(grant, proposal_digest=_seal(grant.id,names,previous,mode,request))
    db.execute('INSERT INTO channel_health_proposals(id,identity,metrics,previous_mobile,mode,request_id) VALUES(?,?,?,?,?,?)',
               (grant.id, grant.identity, encode(names), previous, mode, request))
    return grant


def enrollment_key(instance, owner, account):
    # SQLite never compares a BLOB equal to a Cloud instance (TEXT). This
    # keeps even retired member phones out of a predecessor's day reducer.
    if owner == account:
        return instance
    return hashlib.sha256(encode(['person', instance, owner, account]).encode()).digest()


def private_key(grant):
    return enrollment_key(grant.instance, grant.owner, grant.account)


def _live_row(grant, mobile, source):
    predicate = 'id=? AND instance_id=? AND revoked_at IS NULL'
    args = (mobile, private_key(grant))
    if source is None:
        return predicate + ' AND owner_subject=?', (*args, grant.owner)
    return predicate, args


def _device(db, grant, source=None):
    where, args = _live_row(grant, grant.mobile, source)
    if source is not None:
        # Channel uploads and attempt evidence use the id, scope, metrics and sequence;
        # the stored person label is neither fetched nor consulted.
        return db.execute('SELECT id,instance_id,metrics,device_seq FROM devices WHERE ' + where, args).fetchone()
    return db.execute('SELECT * FROM devices WHERE ' + where, args).fetchone()


def touch_source(db, grant, now, *, source=None):
    stamp = datetime.fromtimestamp(now, timezone.utc).isoformat()
    where, args = _live_row(grant, grant.mobile, source)
    if db.execute('UPDATE devices SET last_seen=? WHERE ' + where, (stamp, *args)).rowcount != 1:
        raise unavailable()


def checked_proposal(db, grant):
    """Validate the private receipt for this exact published grant, without applying it."""
    p = db.execute('SELECT * FROM channel_health_proposals WHERE id=? AND identity=?',
                   (grant.id, grant.identity)).fetchone()
    if not p or p['applied'] not in (0, 1):
        raise unavailable()
    names = stored_metrics(p['metrics'])
    if grant.proposal_digest != _seal(grant.id,names,p['previous_mobile'],p['mode'],p['request_id']):
        raise unavailable()
    return p, names


def activate(db, grant, link, now, *, on_applied=None, source=None):
    """Called only AFTER the registry accepted and rechecked this exact incarnation."""
    p, names = checked_proposal(db, grant)
    device = _device(db, grant, source)
    if not p['applied']:
        stamp = datetime.fromtimestamp(now, timezone.utc).isoformat()
        if p['mode'] == 'new':
            if device:
                raise unavailable()
            # This column is required by the old schema; never install a second
            # bearer or a digest the old authenticator could match.
            db.execute('INSERT INTO devices(id,credential_hash,instance_id,owner,owner_subject,name,app_version,'
                       'metrics,created_at,last_seen) VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (grant.mobile,'channel:'+grant.id,private_key(grant),'',grant.owner if source is None else None,link['display_name'] or 'iPhone',
                        stored_manifest(link).get('app_version',''),p['metrics'],stamp,stamp))
        elif p['mode'] == 'expand' and device:
            where, args = _live_row(grant, grant.mobile, source)
            db.execute('UPDATE devices SET metrics=? WHERE ' + where, (p['metrics'], *args))
        elif p['mode'] != 'adopt' or not device:
            raise unavailable()
        if p['previous_mobile'] and p['previous_mobile'] != grant.mobile:
            # This immutable private identity was frozen while observing the
            # displaced producer. Never retire by instance or registry device alone.
            where, args = _live_row(grant, p['previous_mobile'], source)
            db.execute('UPDATE devices SET revoked_at=?,polling_until=NULL WHERE ' + where, (stamp, *args))
        if p['request_id']:
            req = queue.find_request(db,p['request_id'],instance=grant.instance,subject=grant.account,
                                     device_id=grant.device,epoch=grant.epoch)
            if req is not None and req['state'] in queue.PENDING:
                bind_attempt(db,req,grant)
        device = _device(db, grant, source)
    if not device or set(stored_metrics(device['metrics'])) != set(names) or (
            type(device['device_seq']) is not int or device['device_seq'] < 0):
        raise unavailable()
    if not p['applied']:
        # The winner was bound first and keeps its lease. Reconcile the other
        # offers before any claim/enqueue can filter on the published revision.
        reconcile_connects(db,target(link),now,confirmed=names,seq_floor=device['device_seq'])
        db.execute('UPDATE channel_health_proposals SET applied=1 WHERE id=? AND identity=?', (grant.id, grant.identity))
        if on_applied:
            on_applied()
    return device


def target(link):
    return queue.Target(link['epoch'],link['device_id'],link['display_name'] or 'iPhone',link['instance_id'],
                        link['subject'],link['grant_revision'],link['binding'])


def attempt_key(req):
    return (req['id'], req['instance_id'], req['subject'], req['device_id'], req['epoch'])


_ATTEMPT = 'request=? AND instance=? AND account=? AND device=? AND epoch=?'


def remember(db, req, grant, device):
    floor = device['device_seq'] if device is not None else 0
    if type(floor) is not int or floor < 0:
        raise unavailable()
    # A refresh targets the grant at enqueue. A connect (including expansion)
    # has no completion grant until its own signed decision is published.
    grant_id = grant.id if grant and req['operation'] == 'health.refresh' else None
    db.execute('INSERT INTO channel_health_attempts(request,instance,account,device,epoch,seq_floor,grant_id) '
               'VALUES(?,?,?,?,?,?,?)', (*attempt_key(req),floor,grant_id))


def attempt(db, req):
    row = db.execute('SELECT * FROM channel_health_attempts WHERE '+_ATTEMPT, attempt_key(req)).fetchone()
    if not row or type(row['seq_floor']) is not int or row['seq_floor'] < 0:
        raise unavailable()
    return row


def applied_additions(db, req, args):
    """The proposal applied to this attempt, independent of today's grant or device."""
    gid = attempt(db, req)['grant_id']
    if gid is None:
        return []  # a failed connect need not have reached consent
    proposal = db.execute('SELECT metrics FROM channel_health_proposals WHERE id=? AND request_id=? AND applied=1',
                          (gid, req['id'])).fetchone()
    if proposal is None:
        raise unavailable()
    return sorted(set(stored_metrics(proposal['metrics'])) - set(args['confirmed_metrics']))


def display(db, req, generation):
    a = attempt(db, req)
    lease = req['lease_token']
    if not lease:
        raise unavailable()
    if a['displayed'] is not None and a['displayed'] != generation:
        # The winning request can itself be redelivered after publication. It
        # is recovering the same decision, not asking to replace that grant.
        if db.execute('SELECT 1 FROM channel_health_proposals WHERE id=? AND request_id=? AND applied=1',
                      (generation, req['id'])).fetchone():
            return lease, display_id(req['id'],lease,a['displayed'])
        # Signed page requests do not carry a lease. A stale native sheet must
        # never be able to consume the replacement sheet's approval.
        if a['display_lease'] == lease:
            lease = secrets.token_urlsafe(32)
            queue.update_request(db, req, 'lease_token=?', (lease,))
    db.execute('UPDATE channel_health_attempts SET displayed=?,display_lease=? WHERE '+_ATTEMPT,
               (generation, lease, *attempt_key(req)))
    return lease, display_id(req['id'],lease,generation)


def display_id(rid, lease, predecessor):
    return hashlib.sha256(encode(['health.connect.display.v1',rid,lease,predecessor]).encode()).hexdigest()[:32]


def reconcile_connects(db, target, now, *, confirmed, seq_floor):
    """Advance only unspent offers across a proved, single-revision transition."""
    args = wire.health_args('health.connect', {}, confirmed)
    for req in queue.pending_connects_at_revision(db,target,target.grant_revision-1):
        if req['created'] > now:
            raise MobileError('instance_eligibility_unavailable', 503)
        if req['deadline'] <= now or attempt(db,req)['grant_id'] is not None:
            continue  # expired or already waiting for evidence under the old grant
        if not args['metrics']:
            # Another request covered the entire offer. This request had no
            # consent or receipt of its own; its continuation remains owed.
            queue._end(db,req,'canceled',wire.ALREADY_CONNECTED,now)
            continue
        # Preserve the invocation, deadline and callback. The old lease cannot
        # speak for a different offer; normal admission issues its successor.
        dedup = queue.request_dedup(target,req['operation'],args,req['session_id'])
        queue.update_request(db,req,"args=?,dedup=?,grant_revision=?,state='waiting_for_device',"
                             'lease_token=NULL,lease_until=NULL',(encode(args),dedup,target.grant_revision))
        # Retain only the fact of the prior display so a late signed-page
        # decision gets source_changed. It is not a lease on the new offer.
        db.execute('UPDATE channel_health_attempts SET seq_floor=?,display_lease=NULL WHERE '+_ATTEMPT,
                   (seq_floor,*attempt_key(req)))


def bind_attempt(db, req, grant):
    db.execute('UPDATE channel_health_attempts SET grant_id=? WHERE '+_ATTEMPT, (grant.id,*attempt_key(req)))
    queue.update_request(db, req, 'grant_revision=?', (grant.revision,))


def _mask(names):
    return sum(1 << METRICS.index(name) for name in set(names))


def note_recent(db, grant, link, payload, now):
    if payload.get('stream') != 'recent':
        return
    zone = stored_manifest(link).get('timezone')
    if zone is None:
        return  # Adoption may precede the first manifest; no phone-day evidence yet.
    if payload['window']['to'] != datetime.fromtimestamp(now, ZoneInfo(zone)).date().isoformat():
        return  # a valid queued upload can write days without proving recent work
    good = set(payload['window']['metrics']) - {f['metric'] for f in payload['failures']}
    if good:
        db.execute('INSERT INTO channel_health_recent VALUES(?,?,?) ON CONFLICT(grant_id,scope) '
                   'DO UPDATE SET seq=excluded.seq', (grant.id,_mask(good),payload['device_seq']))


def previously_synced(db, grant, names):
    return set(names) <= {row[0] for row in db.execute(
        'SELECT metric FROM metric_sync WHERE device_id=? AND synced_at IS NOT NULL', (grant.mobile,))}


def covered_metrics(db, req, grant, device):
    a = attempt(db, req)
    if a['grant_id'] != grant.id:
        return False
    args = json.loads(req['args'])
    required = set(metrics(args['metrics']))
    if req['operation'] == 'health.connect':
        # Activation verified the device scope against the sealed publication.
        # Its difference from the pre-consent scope is exactly what was approved;
        # don't change the immutable offer just to evaluate a completion.
        approved = set(stored_metrics(device['metrics'])) - set(args['confirmed_metrics'])
        if not approved or not approved <= required:
            raise unavailable()
        required = approved
    mask = _mask(required)
    # One ACK must cover the complete requested set. A collection of partial
    # windows, even from the same grant, is not that ACK.
    # At most 2**len(METRICS)-1 masks. Do not let SQLite type coercion turn
    # damaged text in a sequence column into a positive receipt.
    covered = False
    for scope, seq in db.execute('SELECT scope,seq FROM channel_health_recent WHERE grant_id=?', (grant.id,)):
        if type(scope) is not int or not 0 < scope < 1 << len(METRICS) or type(seq) is not int or seq < 1:
            raise unavailable()
        covered |= scope & mask == mask and seq > a['seq_floor']
    return sorted(required) if covered else None
