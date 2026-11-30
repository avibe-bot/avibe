"""Index a proved, surviving released enrollment; never manufacture one from a reservation."""
from datetime import datetime
import time

from sqlalchemy import select

from storage import device_channel_registry as links, device_health_source as sources
from storage.device_legacy_cut import VerifiedSource, readonly, require
from storage.models import device_health_links as associations, remote_device_sessions as sessions, state_meta


def index_health(source: VerifiedSource, reg, owner: links.Owner) -> bool:
    """Caller owns config/registry writer and live owner proof. An unassociated row is complete.

    Both frozen and current evidence matter: a later report cannot retroactively
    identify a pairing, and frozen ownership must not undo a later sign-out.
    """
    now = time.time()  # private last_seen carries fractional seconds; do not truncate the admission clock
    sources.admit(reg, owner)
    if source.private is None or sources.slot(reg, owner) is not None:
        return False
    with readonly(source.baseline / 'private.sqlite3', immutable=True) as frozen, \
            readonly(source.baseline / 'main.sqlite3', immutable=True) as witnesses:
        old = frozen.execute('SELECT * FROM device_private_devices WHERE revoked_at IS NULL ORDER BY created_at DESC LIMIT 1').fetchone()
        if not old or old['instance_id'] != owner.instance or old['owner_subject'] not in (None, owner.subject):
            return False
        mid = old['id']
        historical = witnesses.execute('SELECT * FROM device_health_links WHERE mobile_id=?', (mid,)).fetchone()
        if (not historical or (historical['binding'], historical['subject']) != (owner.binding, owner.subject)
                or not historical['linked_at'] or historical['cleanup_pending'] == 1):
            return False
        device = historical['device_id']
        scope = (owner.binding, owner.subject, device)
        if not witnesses.execute("SELECT 1 FROM remote_device_sessions WHERE binding=? AND subject=? AND device_id=? "
                                 "AND identity_source='installation' AND kind='iphone_app' LIMIT 1", scope).fetchone():
            return False
        key = 'device.health.disconnect.' + mid
        if (witnesses.execute('SELECT 1 FROM state_meta WHERE key=?', (key,)).fetchone() or
                reg.scalar(select(state_meta.c.key).where(state_meta.c.key == key)) or
                reg.scalar(select(sources.owner_checks.c.mobile_id).where(sources.owner_checks.c.mobile_id == mid))):
            return False
        assoc = reg.execute(select(associations).where(associations.c.mobile_id == mid)).mappings().first()
        if (not assoc or (assoc['binding'], assoc['subject'], assoc['device_id']) != scope or not assoc['linked_at'] or
                assoc['cleanup_pending'] == 1 or links.device_registry.binding_retired(reg, owner.binding)):
            return False
        if not reg.scalar(select(sessions.c.session_id).where(
                sessions.c.binding == owner.binding, sessions.c.subject == owner.subject, sessions.c.device_id == device,
                sessions.c.kind == 'iphone_app', sessions.c.identity_source == 'installation', sessions.c.expires_at > now).limit(1)):
            return False
        require(sources.valid_digest(old['credential_hash']))
        if assoc['code_hash'] and (historical['code_hash'] != assoc['code_hash'] or frozen.execute(
                'SELECT 1 FROM device_private_pairings WHERE code_hash=?', (assoc['code_hash'],)).fetchone()):
            return False
    with source.mobile_store().transaction() as private:
        live = private.execute('SELECT * FROM devices WHERE revoked_at IS NULL ORDER BY created_at DESC LIMIT 1').fetchone()
        if (not live or any(live[k] != old[k] for k in ('id','instance_id','credential_hash'))
                or live['owner_subject'] not in (old['owner_subject'], owner.subject)):
            return False
        if assoc['code_hash'] and private.execute('SELECT 1 FROM pairings WHERE code_hash=?', (assoc['code_hash'],)).fetchone():
            return False
        seen = datetime.fromisoformat(live['last_seen'])
        require(seen.tzinfo and 0 <= seen.timestamp() <= now)
        if now - seen.timestamp() >= links.IDLE:
            return False
        if assoc['code_hash'] or assoc['cleanup_pending'] == 2:
            # pair() used this exact reserved ID in the committed private transaction.
            # Only finish its main checkpoint. A reserved ID without that row was never a grant.
            reg.execute(associations.update().where(associations.c.mobile_id == mid, associations.c.binding == owner.binding,
                        associations.c.subject == owner.subject, associations.c.device_id == device).values(
                        code_hash=None, cleanup_pending=None))
        if live['owner_subject'] is None:
            # The exact signed association proved this row; an email alone never can. This
            # promotion may commit first: a retry accepts only the identical proven subject.
            private.execute('UPDATE devices SET owner_subject=? WHERE id=? AND owner_subject IS NULL', (owner.subject, mid))
            # The released request can still be queued after the pairing and first upload committed.
            for field in ('device_id', 'consent_device_id'):
                private.execute(f'UPDATE requests SET owner_subject=? WHERE {field}=? AND instance_id=? AND owner_subject IS NULL',
                                (owner.subject, mid, owner.instance))
        sources.index_legacy(reg, private, owner, now)
        return True
