"""Split released Health enrollments under registry → private, never on startup."""
import json
import time

from core.mobile_health_contract import MobileError
from storage import device_health_source as sources, device_health_data as data
from storage.models import state_meta


PARTITION = 'device.health.partition.v2'  # includes accounts with only historical days


def receipts(db, *, applied_only):
    """A damaged receipt identifies only itself, not a person. Never hide a DB error."""
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='channel_health_proposals'").fetchone():
        return
    query = 'SELECT * FROM channel_health_proposals' + (' WHERE applied=1' if applied_only else '')
    for proposal in db.execute(query):
        try:
            g = sources.published_grant(dict(grant=json.loads(proposal['identity']), replay=None))
            if g.id != proposal['id']:
                raise ValueError
            data.checked_proposal(db, g)
            if g.account != g.owner:
                if proposal['mode'] not in ('new', 'expand'):
                    raise ValueError
                if proposal['applied'] and proposal['mode'] == 'new':
                    row = db.execute('SELECT instance_id,credential_hash FROM devices WHERE id=?', (g.mobile,)).fetchone()
                    if not row or row[0] not in (g.instance, data.private_key(g)) or row[1] != 'channel:' + g.id:
                        raise ValueError
        except (MobileError, ValueError, TypeError, KeyError, RecursionError):
            g = None
        yield g, proposal


def proposals(db, *, applied_only=True):
    seen, members, established = {}, set(), set()
    for g, proposal in receipts(db, applied_only=applied_only):
        if not g:
            raise data.unavailable()
        identity = g.instance, g.owner, g.account
        if seen.setdefault(g.mobile, identity) != identity:
            raise data.unavailable()
        if proposal['applied'] and g.account != g.owner:
            members.add(g.mobile)
            if proposal['mode'] == 'new':
                established.add(g.mobile)
        yield g, proposal
    if members != established:
        raise data.unavailable()


def needed(reg, incarnation):
    return incarnation and not reg.exec_driver_sql('SELECT 1 FROM state_meta WHERE key=? AND value_json=?',
                                                     (PARTITION, data.encode(incarnation))).first()


def recover(opener):
    """Opportunistic migration for homes with no new Health traffic."""
    from storage import device_health_retirement as retire
    from storage.db import get_cached_sqlite_engine
    with get_cached_sqlite_engine().connect() as reg:
        if not needed(reg, retire._queue_id(reg)):
            return
    with retire.writer() as reg:
        incarnation = retire._queue_id(reg)
        if (not needed(reg, incarnation) or retire.pending(reg) or retire.pending_withdrawal(reg)
                or sources.health_serving_pending(reg)):
            return
        with retire.paired(reg, opener).mobile_store().transaction(timeout=0) as db:
            split(reg, db, incarnation)


def split(reg, db, incarnation):
    """Private commit first. A crash before publication repeats the exact same moves."""
    if not needed(reg, incarnation):
        return
    from storage.device_request_store import require_incarnation
    from storage.device_health_access import track
    require_incarnation(db, incarnation)
    for g, proposal in proposals(db):
        track(reg, g)
        if g.account != g.owner and proposal['mode'] == 'new':
            db.execute('UPDATE devices SET instance_id=? WHERE id=? AND instance_id=?',
                       (data.private_key(g), g.mobile, g.instance))
    for key, raw in list(sources.publications(reg)):
        try:
            slot = json.loads(raw)
            if slot['kind'] != 'grant':
                continue
            g = sources.published_grant(slot)
        except (ValueError, TypeError, KeyError, RecursionError):
            continue  # damaged slots are not evidence and must not prevent unrelated work
        if g.account != g.owner and key in (sources.grant_key(g), sources._slot_key(sources.grant_owner(g))):
            # Older in-place transfers could leave the old slot after revoking
            # its link and purging its private receipt. Never move or revive a
            # publication without its receipt, or make it veto a successor.
            if not db.execute('SELECT 1 FROM channel_health_proposals WHERE id=?', (g.id,)).fetchone():
                if not reg.exec_driver_sql('SELECT 1 FROM device_channel_links WHERE grant_id=? AND epoch=?',
                                           (g.id, g.epoch)).first():
                    continue
            data.checked_proposal(db, g)
            track(reg, g)
            if key == sources.grant_key(g):
                continue
            if reg.exec_driver_sql('SELECT 1 FROM state_meta WHERE key=?', (sources.grant_key(g),)).first():
                raise data.unavailable()
            reg.execute(state_meta.update().where(state_meta.c.key == key).values(key=sources.grant_key(g)))
    sources._set_meta(reg, PARTITION, incarnation, time.time())
