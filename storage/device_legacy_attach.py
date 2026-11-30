"""Attach a sealed set to the first committed link. Only opaque receipts live in main."""
from __future__ import annotations

import hashlib
import json

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from storage import device_channel_registry as registry, device_request_store as queue
from typing import TYPE_CHECKING

from storage.device_legacy_cut import require, stage_items

if TYPE_CHECKING:
    from storage.device_cutover import SealedSource
from storage.models import device_activity_events as events, state_meta

ROOT = 'device.legacy.schedule.v1:'


def _key(*parts):
    return ROOT + hashlib.sha256(queue._json(parts).encode()).hexdigest()


def _get(reg, key):
    raw = reg.scalar(select(state_meta.c.value_json).where(state_meta.c.key == key))
    return None if raw is None else json.loads(raw)


def _record(reg, key, value, now):
    reg.execute(insert(state_meta).values(key=key, value_json=queue._json(value), updated_at=queue._instant(now))
                .on_conflict_do_nothing(index_elements=['key']))
    require(_get(reg, key) == value)


def prepare(source: SealedSource, engine, now):
    """Service startup only, before serving. Never hold the registry writer during the scan."""
    if not stage_items(source):
        return  # A truly empty private root stays empty.
    store = source.mobile_store()
    with store.transaction(read_only=True) as db:
        groups = db.execute("SELECT binding,instance,subject,device,alias,count(*),min(since) FROM channel_legacy_items "
                            "WHERE cut=? AND outcome='staged' GROUP BY binding,instance,subject,device,alias",
                            (source.cut,)).fetchall()
    if groups:
        identity = queue.install(store)
        with engine.begin() as reg:
            reg.exec_driver_sql('BEGIN IMMEDIATE')
            _record(reg, 'device_channel_queue_incarnation_v1', identity, now)
            _record(reg, ROOT + 'cut', source.cut, now)
            for binding, instance, subject, device, alias, count, since in groups:
                _record(reg, _key('target', binding, instance, subject, device, alias), [source.cut, count, since], now)


def bind_first_link(reg, owner, installation, epoch, now):
    """Called inside both kinds of successful redeem; rollback cannot consume the target."""
    device, subject, alias = (installation[k] for k in ('device_id', 'subject', 'schedule_alias'))
    if not alias:
        return
    key = _key('target', owner.binding, owner.instance, subject, device, alias)
    stage = _get(reg, key)
    if stage is None or _get(reg, key + ':first') is not None:
        return
    if _get(reg, _key('detached', owner.binding, subject, device)) is not None:
        return
    cut, count, since = stage
    if subject != owner.subject or reg.scalar(select(events.c.id).where(events.c.binding == owner.binding,
            events.c.subject == subject, events.c.device_id == device, events.c.kind == 'signedOut', events.c.at >= since).limit(1)):
        return
    _record(reg, key + ':first', epoch, now)
    _record(reg, _key('epoch', epoch), [cut, count, alias, owner.pairing_epoch, owner.subject], now)


def detach(reg, binding, subject, device, now):
    # Sign-out may precede first redeem by months, past ordinary activity retention.
    if _get(reg, ROOT + 'cut'):
        _record(reg, _key('detached', binding, subject, device), True, now)


def publish(reg, db, owner, row, now):
    """Same admitted private writer as list/create/cancel; all or nothing for this target."""
    phase = _get(reg, _key('epoch', row['epoch']))
    if phase is None:
        return
    registry.require_pairing(row, owner)
    cut, count, alias, pairing, subject = phase
    require((pairing, subject) == (owner.pairing_epoch, owner.subject) and type(count) is int and count > 0)
    t = queue.Target(row['epoch'], row['device_id'], row['display_name'] or 'iPhone', owner.instance,
                     row['subject'], row['grant_revision'], owner.binding)
    done = db.execute('SELECT cut FROM channel_legacy_publications WHERE epoch=?', (t.epoch,)).fetchone()
    if done:
        require(done[0] == cut)
        return
    matched = 0
    for item in db.execute("SELECT * FROM channel_legacy_items WHERE cut=? AND binding=? AND instance=? AND subject=? "
                           "AND device=? AND alias=? AND outcome='staged' ORDER BY id",
                           (cut, t.binding, t.instance, t.subject, t.device_id, alias)):
        args = json.loads(item['args'])
        op = item['kind'] + '.create'
        summary = {**args, 'id':item['request'], 'operation':op, 'capability':item['kind'], 'device_id':t.device_id,
                   'device':t.name, 'state':'done', 'notified':False}
        intent = queue.request_dedup(t, op, args, item['session'])
        db.execute("INSERT INTO channel_items(id,epoch,device_id,instance_id,subject,capability,args,state,updated,last_removal,"
                   "origin_session,origin_intent,origin_request,legacy_identifier) VALUES(?,?,?,?,?,?,?,'set',?,?,?,?,?,?)",
                   (item['id'],t.epoch,t.device_id,t.instance,t.subject,item['kind'],queue._json(args),now,item['removal'],
                    item['session'],intent,queue._json(summary),item['identifier']))
        decoded = queue.find_item(db, item['id'], **queue._scope(t))
        require(decoded and decoded['legacy_identifier'] == item['identifier'] and decoded['last_removal'] == item['removal'])
        matched += 1
    require(matched == count)
    db.execute('INSERT OR IGNORE INTO channel_epochs VALUES(?,?,?,?,?)', (t.epoch,t.binding,t.instance,t.subject,t.device_id))
    db.execute('INSERT INTO channel_legacy_publications VALUES(?,?)', (t.epoch, cut))


def staged_target(reg, db, owner, item):
    cut = _get(reg, ROOT + 'cut')
    if cut is not None:
        candidate = db.execute("SELECT device,kind FROM channel_legacy_items WHERE id=? AND cut=? AND instance=? AND binding=? "
                               "AND outcome='staged'", (item, cut, owner.instance, owner.binding)).fetchone()
        if candidate:
            return tuple(candidate)
    return None
