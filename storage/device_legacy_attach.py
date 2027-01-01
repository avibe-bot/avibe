"""Attach a sealed set to the first committed link. Only opaque receipts live in main."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING

from core.mobile_health_contract import MobileError
from storage import device_legacy_schedule_evidence as evidence
from storage import device_request_store as queue
from storage.device_legacy_cut import OPS, require, stage_items

if TYPE_CHECKING:
    from storage.device_cutover import SealedSource

ROOT = 'device.legacy.schedule.v1:'


def _key(*parts):
    return ROOT + hashlib.sha256(queue._json(parts).encode()).hexdigest()


def _get(reg, key):
    if isinstance(reg, sqlite3.Connection):
        row = reg.execute('SELECT value_json FROM state_meta WHERE key=?', (key,)).fetchone()
        raw = None if row is None else row[0]
    else:
        from sqlalchemy import select
        from storage.models import state_meta

        raw = reg.scalar(select(state_meta.c.value_json).where(state_meta.c.key == key))
    return None if raw is None else json.loads(raw)


def _record(reg, key, value, now):
    if isinstance(reg, sqlite3.Connection):
        reg.execute(
            'INSERT OR IGNORE INTO state_meta(key,value_json,updated_at) VALUES(?,?,?)',
            (key, queue._json(value), queue._instant(now)),
        )
    else:
        from sqlalchemy.dialects.sqlite import insert
        from storage.models import state_meta

        reg.execute(insert(state_meta).values(key=key, value_json=queue._json(value), updated_at=queue._instant(now))
                    .on_conflict_do_nothing(index_elements=['key']))
    require(_get(reg, key) == value)


def _stage_signature(reg, source, proof):
    """Bind completed carry-over to its proof, destination and main receipts."""
    import os
    if proof is None or os.name == 'nt':
        return None  # Never reuse a witness without a trustworthy change clock.
    dest = source.private or source.main.parent / 'mobile' / 'device-v1.sqlite3'
    files = []
    for suffix in ('', '-wal', '-journal'):
        try:
            st = dest.with_name(dest.name + suffix).lstat()
        except FileNotFoundError:
            files.append(None)
        else:
            files.append([st.st_dev, st.st_ino, st.st_mode, st.st_nlink, st.st_size, st.st_mtime_ns, st.st_ctime_ns])
    digest = hashlib.sha256()
    sql = ("SELECT key,value_json FROM state_meta WHERE key GLOB 'device.legacy.schedule.v1:*' "
           "OR key='device_channel_queue_incarnation_v1' ORDER BY key")
    rows = reg.execute(sql) if isinstance(reg, sqlite3.Connection) else reg.exec_driver_sql(sql)
    for key, value in rows:
        digest.update(json.dumps([key, value], separators=(',', ':')).encode())
    return [source.cut, proof, files, digest.hexdigest()]


def stage_paired_start(*, proof=None):
    """Replay durable schedule dispositions and notice debt before controller startup."""
    import time
    from config import paths
    from storage import device_legacy_notice
    from storage.device_cutover import open_paired_source
    from storage.registry_binding import RegistryBinding

    binding = RegistryBinding(paths.get_sqlite_state_path())
    binding.check()
    key = 'device.legacy.stage-complete.v1'
    with closing(sqlite3.connect(binding.path.as_uri() + '?mode=ro', uri=True, timeout=5.0, isolation_level=None)) as reg:
        reg.execute('PRAGMA busy_timeout = 5000')
        reg.execute('BEGIN')
        try:
            source = open_paired_source(reg)
            signature = _stage_signature(reg, source, proof)
            if signature is not None and _get(reg, key) == signature:
                return
        finally:
            if reg.in_transaction:
                reg.rollback()
    def _open_bound_writer():
        reg = binding.open_writer(sqlite3.connect, timeout=5.0, isolation_level=None)
        reg.execute('PRAGMA busy_timeout = 5000')
        return reg

    prepare(source, None, int(time.time()), binding=binding, open_writer=_open_bound_writer)
    # Staging records debt only. Delivery and receipt reconciliation can retry
    # independently, and must never start the released callback producer.
    device_legacy_notice.stage(source)
    if signature is not None:
        with closing(_open_bound_writer()) as reg:
            reg.execute('BEGIN IMMEDIATE')
            try:
                binding.check()
                signature = _stage_signature(reg, source, proof)
                reg.execute('INSERT OR REPLACE INTO state_meta(key,value_json,updated_at) VALUES(?,?,CURRENT_TIMESTAMP)',
                            (key, json.dumps(signature, separators=(',', ':'))))
                reg.commit()
            except BaseException:
                if reg.in_transaction:
                    reg.rollback()
                raise


def prepare(source: SealedSource, engine, now, *, binding=None, open_writer=None):
    """Service startup only, before serving. Never hold the registry writer during the scan."""
    if not stage_items(source):
        return  # A truly empty private root stays empty.
    if engine is None and open_writer is None:
        from storage.db import get_cached_sqlite_engine

        engine = get_cached_sqlite_engine()
    store = source.mobile_store()
    groups = {}
    with store.transaction() as db:
        for raw in evidence.raw_rows(db, "SELECT rowid,binding,instance,subject,device,alias,since FROM channel_legacy_items "
                                     "WHERE cut=? AND outcome='staged'", (source.cut,)):
            try:
                staged = evidence.decoded(raw)
                target = tuple(staged[k] for k in ('binding','instance','subject','device','alias'))
                evidence.expect(all(isinstance(value,str) and value for value in target) and type(staged['since']) is int)
            except evidence.BAD_VALUE:
                db.execute("UPDATE channel_legacy_items SET outcome='quarantine' WHERE rowid=?", (raw['rowid'],))
                continue
            count, since = groups.get(target, (0,staged['since']))
            groups[target] = count + 1, min(since,staged['since'])
    if not groups:
        if open_writer is not None:
            with closing(open_writer()) as reg:
                reg.execute('BEGIN IMMEDIATE')
                try:
                    if binding is not None:
                        binding.check()
                    _record(reg, ROOT + 'no-targets', source.cut, now)
                    reg.commit()
                except BaseException:
                    if reg.in_transaction:
                        reg.rollback()
                    raise
        else:
            with engine.begin() as reg:
                _record(reg, ROOT + 'no-targets', source.cut, now)
        return
    identity = queue.install(store)
    if open_writer is not None:
        with closing(open_writer()) as reg:
            reg.execute('BEGIN IMMEDIATE')
            try:
                if binding is not None:
                    binding.check()
                _record(reg, 'device_channel_queue_incarnation_v1', identity, now)
                _record(reg, ROOT + 'cut', source.cut, now)
                for target, (count, since) in groups.items():
                    _record(reg, _key('target', *target), [source.cut, count, since], now)
                reg.commit()
            except BaseException:
                if reg.in_transaction:
                    reg.rollback()
                raise
        return
    with engine.begin() as reg:
        reg.exec_driver_sql('BEGIN IMMEDIATE')
        _record(reg, 'device_channel_queue_incarnation_v1', identity, now)
        _record(reg, ROOT + 'cut', source.cut, now)
        for target, (count, since) in groups.items():
            _record(reg, _key('target', *target), [source.cut, count, since], now)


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
    cut, count, _since = stage
    if subject != owner.subject:
        return
    _record(reg, key + ':first', epoch, now)
    _record(reg, _key('epoch', epoch), [cut, count, alias, owner.pairing_epoch, owner.subject], now)


def detach(reg, binding, subject, device, now):
    # Sign-out may precede first redeem by months, past ordinary activity retention.
    if _get(reg, ROOT + 'cut'):
        _record(reg, _key('detached', binding, subject, device), True, now)


def publish(reg, db, owner, row, now):
    """Same admitted private writer as list/create/cancel; all or nothing for this target."""
    from storage import device_channel_registry as registry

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
    for raw in evidence.raw_rows(db, "SELECT rowid AS stage_rowid,* FROM channel_legacy_items WHERE cut=? AND binding=? AND instance=? AND subject=? "
                           "AND device=? AND alias=? AND outcome='staged' ORDER BY id",
                           (cut, t.binding, t.instance, t.subject, t.device_id, alias)):
        matched += 1
        # Decode the proposed item, not a query returning storage errors disguised as a bad row.
        # Losing the group, a table or the store still fails the whole transaction.
        try:
            item = evidence.decoded(raw)
            args = queue._object(item['args'])
            op = evidence.released._kind(item['kind']) + '.create'
            summary = {**args, 'id':item['request'], 'operation':op, 'capability':item['kind'], 'device_id':t.device_id,
                       'device':t.name, 'state':'done', 'notified':False}
            candidate = dict(id=item['id'], epoch=t.epoch, device_id=t.device_id, instance_id=t.instance, subject=t.subject,
                             capability=item['kind'], args=queue._json(args), state='set', updated=now, last_removal=item['removal'],
                             origin_session=item['session'], origin_intent=queue.request_dedup(t, op, args, item['session']),
                             origin_request=queue._json(summary), legacy_identifier=item['identifier'])
            evidence.identifier(item['identifier'], 'systemIdentifier')
            queue.decode_row(candidate, **queue._scope(t))
        except (MobileError, *evidence.BAD_VALUE):
            candidate = None
        if candidate is None or db.execute('SELECT 1 FROM channel_items WHERE id=?', (item['id'],)).fetchone():
            db.execute('UPDATE channel_legacy_items SET publication=? WHERE rowid=?', ('quarantine', raw['stage_rowid']))
            continue
        db.execute(f"INSERT INTO channel_items ({','.join(candidate)}) VALUES ({','.join(':'+k for k in candidate)})", candidate)
    require(matched == count)
    db.execute('INSERT OR IGNORE INTO channel_epochs VALUES(?,?,?,?,?)', (t.epoch,t.binding,t.instance,t.subject,t.device_id))
    db.execute('INSERT INTO channel_legacy_publications VALUES(?,?)', (t.epoch, cut))


def require_empty_queue(reg, source, *, initializing=False):
    """Marker absence alone is never an empty answer: check both paired sides."""
    has_ops = reg.exec_driver_sql(f'SELECT 1 FROM {OPS} LIMIT 1').first() is not None
    store = source.existing_store()
    require(not has_ops or (store is not None and _get(reg, ROOT + 'no-targets') == source.cut))
    require(_get(reg, ROOT + 'cut') is None)
    if store is not None:
        with store.transaction(read_only=True) as private:
            has_queue = private.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name GLOB 'channel_*' "
                                        "AND name NOT GLOB 'channel_legacy_*' LIMIT 1").fetchone()
            if has_queue:
                # Recover a private-only install after an interrupted first create. Never
                # expose an empty answer or adopt an incarnation containing admitted work.
                require(initializing)
                identity = private.execute('SELECT incarnation FROM channel_identity WHERE singleton=1').fetchone()
                require(identity)
                queue.require_incarnation(private, identity[0])
                for table in ('channel_epochs', 'channel_items', 'channel_requests', 'channel_pushes'):
                    require(not private.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone())
            if has_ops:
                try:
                    row = private.execute('SELECT outcome FROM channel_legacy_items WHERE cut=? LIMIT 1', (source.cut,)).fetchone()
                    require(row and not private.execute("SELECT 1 FROM channel_legacy_items WHERE cut=? AND outcome='staged' LIMIT 1",
                                                        (source.cut,)).fetchone())
                except sqlite3.Error as exc:
                    raise MobileError('private_storage_unavailable', 503) from exc


def staged_target(reg, db, owner, item, *, subject):
    cut = _get(reg, ROOT + 'cut')
    if cut is not None:
        candidate = next(evidence.raw_rows(db, "SELECT device,kind FROM channel_legacy_items WHERE id=? AND cut=? AND instance=? AND binding=? "
                              "AND subject=? AND outcome='staged' AND publication IS NULL",
                              (item, cut, owner.instance, owner.binding, subject)), None)
        if candidate:
            try:
                return tuple(evidence.decode(v) for v in candidate)
            except evidence.BAD_VALUE:
                return None
    return None
