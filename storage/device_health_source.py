"""The current Health producer, independent of the link account used as a schedule witness.

The caller holds the config and main registry writer and has a live owner
observation. Publication is a single *main DB* commit; the private proposal
is durable before that commit, and is not consumable on its own.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
import secrets

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from core import device_channel_release
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry
from storage import device_health_data as data
from storage.models import device_health_links as associations, device_health_owner_checks as owner_checks, state_meta


def fingerprint(*parts):
    return hashlib.sha256(data.encode(parts).encode()).hexdigest()


def valid_digest(value):
    return isinstance(value, str) and re.fullmatch('[a-f0-9]{64}', value) is not None


# One registry accompanies one private Health file, even when the binding changes.
ERASE_ROOT = 'device.health.erase-root.v1'
WITHDRAW_ROOT = 'device.health.withdraw-root.v1'
WITHDRAW_PERSON = 'device.health.withdraw-person.v1:'
CLEAR_PERSON = 'device.health.clear-person.v1:'


def person_key(prefix, owner, account):
    if account is None or account == owner.subject:
        return WITHDRAW_ROOT if prefix == WITHDRAW_PERSON else prefix + 'owner'
    # A clear follows the person's retained series through a same-owner
    # rebind. A stop, in contrast, is about a particular instance's link.
    if prefix == CLEAR_PERSON:
        return prefix + fingerprint(owner.subject, account)
    return prefix + fingerprint(owner.instance, owner.subject, account)


def fenced(reg, owner, account, *, allow_closed=False):
    if not allow_closed and account is not None and account != owner.subject:
        from storage.device_health_access import closed
        if closed(reg, owner, account):
            return True
    execute = getattr(reg, 'exec_driver_sql', None) or reg.execute
    return execute('SELECT 1 FROM state_meta WHERE key IN (?,?)',
                   (person_key(WITHDRAW_PERSON, owner, account), person_key(CLEAR_PERSON, owner, account))).fetchone()
TRANSFER_ROOT = 'device.health.owner-transfer.v1'


def transfer_pending(reg):
    execute = getattr(reg, 'exec_driver_sql', None) or reg.execute
    return execute('SELECT value_json FROM state_meta WHERE key=?', (TRANSFER_ROOT,)).fetchone() is not None


def health_serving_pending(reg):
    """Health cannot be served until both independent obligations are settled."""
    from storage.device_health_address import KEY as address_cutoff
    execute = getattr(reg, 'exec_driver_sql', None) or reg.execute
    return execute('SELECT 1 FROM state_meta WHERE key IN (?,?) LIMIT 1',
                   (TRANSFER_ROOT, address_cutoff)).fetchone() is not None


def require_transfer_settled(reg):
    if health_serving_pending(reg):
        raise MobileError('private_storage_unavailable', 503)


SLOT_PREFIX = 'device.health.source.v1:'
MEMBER_PREFIX = 'device.health.member-source.v1:'
SLOT_PREFIXES = (SLOT_PREFIX, MEMBER_PREFIX)


def erase_key(instance):
    """Existing per-instance admission fence; a root erase also covers future instances."""
    return 'device.health.erase.v1:' + fingerprint(instance)


def admit(reg, owner):
    if not device_channel_release.SHIPS_V1:
        raise MobileError('not_found', 404)
    if reg.scalar(select(state_meta.c.key).where(state_meta.c.key.in_((ERASE_ROOT, erase_key(owner.instance))))):
        raise MobileError('instance_eligibility_unavailable', 503)
    require_transfer_settled(reg)
    obs = registry.observations.c
    if not reg.scalar(select(obs.applied).where(obs.binding == owner.binding, obs.instance_id == owner.instance,
                       obs.subject == owner.subject, obs.pairing_epoch == owner.pairing_epoch)):
        raise MobileError('instance_eligibility_unavailable', 503)


def _slot_key(owner, account=None):
    scope = owner.instance, owner.binding, owner.pairing_epoch, owner.subject
    if account is None or account == owner.subject:
        return SLOT_PREFIX + fingerprint(*scope)
    return MEMBER_PREFIX + fingerprint(*scope, account)


def grant_owner(g):
    return registry.Owner(g.binding, g.instance, g.owner, g.pairing)


def grant_key(g):
    return _slot_key(grant_owner(g), g.account)


def publications(reg):
    execute = getattr(reg, 'exec_driver_sql', None) or reg.execute
    for prefix in SLOT_PREFIXES:
        yield from execute('SELECT key, CAST(value_json AS BLOB) FROM state_meta WHERE key>=? AND key<?',
                           (prefix, prefix + '\uffff'))


def _interval_key(owner):
    return 'device.health.legacy-interval.v1:' + fingerprint(owner.binding,owner.instance)


def fence_legacy_interval(reg, owner, now):
    # No private read (or decoding of a possibly damaged old slot) can stop
    # the transfer barrier. No row exists until explicit cutover indexing.
    reg.execute(state_meta.update().where(state_meta.c.key == _interval_key(owner)).values(
        value_json=data.encode('retired'),updated_at=datetime.fromtimestamp(now,timezone.utc).isoformat()))


def _set_meta(reg, key, value, now):
    values = dict(value_json=data.encode(value), updated_at=datetime.fromtimestamp(now, timezone.utc).isoformat())
    reg.execute(insert(state_meta).values(key=key,**values).on_conflict_do_update(index_elements=['key'], set_=values))


def _set(reg, owner, value, now):
    _set_meta(reg,_slot_key(owner),value,now)


def _displacement(owner, link, revision):
    # At most one pending repair per logical phone. Rotation keeps it; another
    # epoch, pairing, owner, private enrollment or revision cannot spend it.
    key = 'device.health.displaced.v1:' + fingerprint(owner.instance,owner.binding,link['subject'],link['device_id'])
    return key, fingerprint(owner.subject,owner.pairing_epoch,link['epoch'],link['health_device_id'],revision)


def take_displacement(reg, owner, link):
    """Only a committed replacement can reopen an offer; grant absence alone cannot."""
    if link['grant_id'] is not None or link['health_device_id'] is None:
        return False
    key, stamp = _displacement(owner,link,link['grant_revision'])
    # The calling writer commits this spend only after private re-offers commit.
    return reg.execute(state_meta.delete().where(state_meta.c.key == key,
                                                state_meta.c.value_json == data.encode(stamp))).rowcount == 1


def published_grant(value):
    grant = data.Grant(**value['grant'])
    if (not all(isinstance(v,str) and v.encode('utf-8') for v in (grant.instance,grant.binding,grant.pairing,
                grant.owner,grant.account,grant.device)) or not re.fullmatch('mdev_[a-f0-9]{32}',grant.mobile)
            or not registry.usable_epoch(grant.epoch) or not registry.usable_epoch(grant.id)
            or not valid_digest(grant.proposal_digest) or type(grant.revision) is not int
            or not 1 <= grant.revision < (1 << 63)):
        raise ValueError
    if value['replay'] is not None and (not isinstance(value['replay'], list) or len(value['replay']) != 2
            or not all(re.fullmatch('[a-f0-9]{64}',v) for v in value['replay'])):
        raise ValueError
    return grant


def slot(reg, owner, account=None):
    execute = getattr(reg, 'exec_driver_sql', None) or reg.execute
    key = _slot_key(owner, account)
    item = execute('SELECT value_json FROM state_meta WHERE key=?', (key,)).fetchone()
    # A read-only snapshot can precede the first post-upgrade Health write.
    if item is None and key != _slot_key(owner):
        key = _slot_key(owner)
        item = execute('SELECT value_json FROM state_meta WHERE key=?', (key,)).fetchone()
    if item is None:
        return None
    try:
        value = json.loads(item[0])
        if value['kind'] == 'grant':
            grant = published_grant(value)
            if (grant.instance,grant.binding,grant.pairing,grant.owner) != (
                    owner.instance,owner.binding,owner.pairing_epoch,owner.subject):
                raise ValueError
            if key not in (_slot_key(owner), grant_key(grant)):
                raise ValueError
            if grant.account != (owner.subject if account is None else account):
                return None
        elif value['kind'] in {'legacy', 'ended_legacy'}:
            if key != _slot_key(owner):
                raise ValueError
            if account is not None and account != owner.subject:
                return None
            if not (re.fullmatch('mdev_[a-f0-9]{32}',value['mobile']) and re.fullmatch('[a-f0-9]{64}',value['digest'])
                    and registry.usable_epoch(value['interval']) and value['account'] == owner.subject
                    and isinstance(value['device'],str) and value['device']):
                raise ValueError
        else:
            raise ValueError
        return value
    except (KeyError, TypeError, ValueError, RecursionError):
        raise MobileError('registry_unavailable', 503) from None


def scoped_link(reg, owner, account, device, now, *, epoch=None):
    predicate = registry.scoped(registry.links, owner, device, link_subject=account)
    rows = registry.read_links(reg, predicate, now, **({'expected_epoch':epoch} if epoch is not None else {}))
    if not rows:
        return None
    row, = rows
    if row['link_state'] == 'indeterminate':
        raise MobileError('instance_eligibility_unavailable', 503)
    if row['link_state'] == 'usable':
        registry.require_pairing(row,owner)
        validate_grant_fields(row)
    return row


def validate_grant_fields(row):
    if type(row['grant_revision']) is not int or row['grant_revision'] < 0 or (
            row['grant_id'] is not None and not registry.usable_epoch(row['grant_id'])):
        raise MobileError('registry_unavailable', 503)


def _association(reg, owner, account, device, mobile):
    row = reg.execute(select(associations).where(associations.c.mobile_id == mobile)).mappings().first()
    if (not row or (row['binding'],row['subject'],row['device_id']) != (owner.binding,account,device)
            or not row['linked_at'] or row['cleanup_pending'] is not None):
        raise MobileError('instance_eligibility_unavailable', 503)
    return row


@dataclass
class Source:
    stamp: str  # includes the previous publication even after authoritative link retirement
    grant: data.Grant | None = None
    link: dict | None = None
    legacy: dict | None = None
    prior_mobile: str | None = None
    local_digest: str | None = None  # private half of an unindexed, non-adoptable generation


def current(reg, owner, now, account=None, *, allow_closed=False):
    admit(reg,owner)
    if fenced(reg, owner, account, allow_closed=allow_closed):
        raise MobileError('instance_eligibility_unavailable', 503)
    value = slot(reg,owner,account)
    if value is None:
        return Source('initial')
    if value['kind'] == 'ended_legacy':
        return Source('retired-legacy:'+value['digest'], prior_mobile=value['mobile'])
    if value['kind'] == 'legacy':
        raw = reg.scalar(select(state_meta.c.value_json).where(state_meta.c.key == _interval_key(owner)))
        try:
            interval = json.loads(raw)
        except (TypeError, ValueError, RecursionError):
            raise MobileError('registry_unavailable', 503) from None
        if interval != 'retired' and not registry.usable_epoch(interval):
            raise MobileError('registry_unavailable', 503)
        if interval != value['interval']:
            return Source('retired-legacy:'+value['digest'], prior_mobile=value['mobile'])
        return Source('legacy:'+value['digest'], legacy=value, prior_mobile=value['mobile'])
    grant = data.Grant(**value['grant'])
    link = scoped_link(reg,owner,grant.account,grant.device,now,epoch=grant.epoch)
    if not link:
        raise MobileError('registry_unavailable', 503)  # missing is not retirement
    if link['link_state'] != 'usable' or (link['grant_id'] is None and link['grant_revision'] > grant.revision):
        return Source('retired:'+grant.id, prior_mobile=grant.mobile)
    if (link['grant_id'],link['grant_revision'],link['health_device_id']) != (grant.id,grant.revision,grant.mobile):
        raise MobileError('registry_unavailable', 503)
    # The exact channel link above is the association for new member phones.
    # A migrated phone also has a legacy association; respect its cleanup fence.
    if grant.account == owner.subject or reg.scalar(select(associations.c.mobile_id).where(
            associations.c.mobile_id == grant.mobile)):
        _association(reg,owner,grant.account,grant.device,grant.mobile)
    return Source(grant.id,grant,link,prior_mobile=grant.mobile)


def replacement_name(reg, owner, src, target):
    if src.grant:
        if (src.grant.account,src.grant.device,src.grant.epoch) == (target['subject'],target['device_id'],target['epoch']):
            return None
        name = src.link['display_name']
    elif src.legacy:
        old = src.legacy
        if (old['account'],old['device']) == (target['subject'],target['device_id']):
            return None
        # A legacy phone may not have a channel link yet. Only a registry name
        # for the proven installation is displayable; never use the private alias.
        c = registry.sessions.c
        name = reg.scalar(select(c.display_name).where(c.binding == owner.binding, c.subject == old['account'],
                          c.device_id == old['device'], c.identity_source == 'installation', c.kind == 'iphone_app')
                          .order_by(c.described_at.desc(), c.session_id).limit(1))
    else:
        return None
    return name if isinstance(name,str) and name.strip() and name.isprintable() and len(name) <= 120 else None


def exact(reg, owner, link, grant_id, now):
    src = current(reg,owner,now,link['subject'])
    if (not src.grant or src.grant.id != grant_id or not src.link or
            (link['subject'],link['device_id'],link['epoch'],link['credential_hash']) !=
            tuple(src.link[k] for k in ('subject','device_id','epoch','credential_hash'))):
        raise MobileError('grant_retired', 409)
    return src.grant


def _link_key(owner, row):
    c = registry.links.c
    return (registry.scoped(registry.links,owner,row['device_id'],link_subject=row['subject']) &
            (c.epoch == row['epoch']) & (c.pairing_epoch == owner.pairing_epoch) &
            (c.credential_hash == row['credential_hash']) & (c.grant_revision == row['grant_revision']))


def legacy_device(reg, private, owner, old, now, *, allow_ended=False, source=None):
    """Classify the indexed row, never substitute an older surviving enrollment."""
    if source is None:
        source = getattr(private, 'paired_source', None)
    columns = '*' if source is None else 'id,instance_id,credential_hash,last_seen,metrics,revoked_at,device_seq'
    row = private.execute(f'SELECT {columns} FROM devices WHERE id=?',(old['mobile'],)).fetchone()
    if reg.scalar(select(owner_checks.c.mobile_id).where(owner_checks.c.mobile_id == old['mobile'])):
        raise MobileError('instance_eligibility_unavailable', 503)
    if (not row or (row['instance_id'], row['credential_hash']) != (owner.instance, old['digest'])
            or (source is None and row['owner_subject'] != owner.subject)):
        raise MobileError('instance_eligibility_unavailable', 503)
    if row['revoked_at'] is not None:
        if allow_ended:
            return None
        raise MobileError('device_revoked', 403)
    try:
        seen = datetime.fromisoformat(row['last_seen'])
        if seen.tzinfo is None or seen.timestamp() < 0 or seen.timestamp() > now:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise MobileError('instance_eligibility_unavailable', 503) from None
    if now - seen.timestamp() >= registry.IDLE:
        if allow_ended:
            return None
        raise MobileError('device_revoked', 403)
    if source is None:
        latest = private.execute('SELECT id FROM devices WHERE revoked_at IS NULL ORDER BY created_at DESC LIMIT 1').fetchone()
    else:
        latest = private.execute('SELECT id FROM devices WHERE instance_id=? AND revoked_at IS NULL '
                                 'ORDER BY created_at DESC,id LIMIT 1', (owner.instance,)).fetchone()
    if not latest or latest[0] != old['mobile']:
        raise MobileError('instance_eligibility_unavailable', 503)
    assoc = _association(reg,owner,old['account'],old['device'],old['mobile'])
    if assoc['code_hash'] or reg.scalar(select(registry.digests.c.state).where(
            registry.digests.c.digest == old['digest'], registry.digests.c.adoption_id == old['mobile'])) != 'adoptable':
        raise MobileError('device_unauthorized', 401)
    return row


def index_legacy(reg, private, owner, now):
    """Only the quiesced cutover may call this; never called at startup or enrollment."""
    admit(reg,owner)
    if slot(reg,owner) is not None:
        return
    row = private.execute('SELECT id,credential_hash FROM devices WHERE revoked_at IS NULL ORDER BY created_at DESC LIMIT 1').fetchone()
    if not row:
        return
    assoc = reg.execute(select(associations).where(associations.c.mobile_id == row['id'])).mappings().first()
    if not assoc or not assoc['device_id'] or assoc['subject'] != owner.subject:
        raise MobileError('instance_eligibility_unavailable', 503)
    value = dict(kind='legacy',mobile=row['id'],digest=row['credential_hash'],account=assoc['subject'],
                 device=assoc['device_id'],interval=secrets.token_hex(16))
    _set_meta(reg,_interval_key(owner),value['interval'],now)
    reg.execute(registry.digests.insert().values(digest=value['digest'],adoption_id=value['mobile'],state='adoptable'))
    if legacy_device(reg,private,owner,value,now,allow_ended=True) is None:
        end_legacy(reg,owner,value,now)
    else:
        _set(reg,owner,value,now)


def _spend_legacy(reg, old):
    d = registry.digests
    spent = reg.execute(d.update().where(d.c.digest == old['digest'], d.c.adoption_id == old['mobile'],
                                         d.c.state == 'adoptable').values(state='adoption_spent'))
    if spent.rowcount != 1:
        raise MobileError('instance_eligibility_unavailable', 503)


def end_legacy(reg, owner, old, now):
    _spend_legacy(reg,old)
    _set(reg,owner,{**old,'kind':'ended_legacy'},now)
    return Source('retired-legacy:'+old['digest'],prior_mobile=old['mobile'])


def publish(reg, owner, link, source, grant, now, *, replay=None):
    # Writer has not been dropped since source and target were rechecked. Signed
    # install, spend(s), displacement, and the recoverable publication are one commit.
    if source.grant and source.grant.epoch != grant.epoch:
        retired = reg.execute(registry.links.update().where(_link_key(owner,source.link),registry.links.c.grant_id == source.grant.id)
                              .values(grant_id=None,grant_revision=source.grant.revision+1))
        if retired.rowcount != 1:
            raise MobileError('source_changed', 409)
        key, stamp = _displacement(owner,source.link,source.grant.revision+1)
        _set_meta(reg,key,stamp,now)
    if source.legacy:
        _spend_legacy(reg,source.legacy)
    changed = reg.execute(registry.links.update().where(_link_key(owner,link)).values(
        health_device_id=grant.mobile, grant_id=grant.id, grant_revision=grant.revision, last_seen=int(now)))
    if changed.rowcount != 1:
        raise MobileError('source_changed', 409)
    if grant.account == owner.subject:
        if not reg.scalar(select(associations.c.mobile_id).where(associations.c.mobile_id == grant.mobile)):
            reg.execute(associations.insert().values(mobile_id=grant.mobile,binding=owner.binding,subject=grant.account,
                        device_id=grant.device,linked_at=datetime.fromtimestamp(now,timezone.utc).isoformat()))
        _association(reg,owner,grant.account,grant.device,grant.mobile)
    else:
        from storage.device_health_access import track
        track(reg, grant, publishing=True)
    # Keep a value-free, expiring witness to why the old decision cannot be
    # consumed. A known, superseded proof is not an unknown credential.
    c = registry.codes.c
    reg.execute(registry.codes.update().where(c.binding == owner.binding,c.instance_id == owner.instance,
                c.pairing_epoch == owner.pairing_epoch,c.subject == grant.account,
                c.kind == 'consent',c.digest.is_not(None)).values(challenge='superseded'))
    _set_meta(reg,grant_key(grant),dict(kind='grant',grant=asdict(grant),replay=replay),now)


def new_grant(owner, link, mobile=None):
    return data.Grant(owner.instance,owner.binding,owner.pairing_epoch,owner.subject,link['subject'],
                      link['device_id'],link['epoch'],mobile or 'mdev_'+secrets.token_hex(16),
                      link['grant_revision']+1,secrets.token_hex(16))
