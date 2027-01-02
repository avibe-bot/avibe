"""Durable, private device intents. The caller holds the registry authority fence.

A lease conveys the right to return evidence, not the right to start an expired
OS write. The create's immutable result is distinct from its item's lifetime.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import re
import secrets
import sqlite3

from core import device_channel_contract as wire
from core.mobile_health_contract import METRICS, MobileError, object_fields, text, timezone_name
from storage.mobile_store import MobileStore, existing_mobile_store_path, open_mobile_reader

PENDING = ("waiting_for_device", "waiting_for_user")
LEASE_SECONDS = 60
_WORK_SCOPE = 'epoch=? AND device_id=? AND instance_id=? AND subject=?'
_WORK_KEY = 'id=? AND ' + _WORK_SCOPE
_ENSURE_ORDER = "CASE state WHEN 'set' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END,id"
_RETIRING = "(ended IS NULL OR continuation IN ('pending','claimed'))"
_RETIRE_BATCH = 'SELECT * FROM channel_requests WHERE epoch=? AND ' + _RETIRING + ' LIMIT 100'
SCHEMA = """
CREATE TABLE IF NOT EXISTS channel_requests (
 id TEXT PRIMARY KEY, epoch TEXT NOT NULL, device_id TEXT NOT NULL,
 device_name TEXT NOT NULL, instance_id TEXT NOT NULL, subject TEXT NOT NULL,
 operation TEXT NOT NULL, item_id TEXT, generation INTEGER NOT NULL,
 session_id TEXT, invocation_metadata TEXT, args TEXT NOT NULL, dedup TEXT UNIQUE, grant_revision INTEGER,
 state TEXT NOT NULL, reason TEXT, created REAL NOT NULL, deadline REAL NOT NULL,
 lease_token TEXT, lease_until REAL, receipt TEXT, ended REAL, notified INTEGER NOT NULL DEFAULT 0,
 alert_reserved INTEGER NOT NULL DEFAULT 0, callback_run TEXT NOT NULL UNIQUE,
 continuation TEXT NOT NULL, waiter TEXT, waiter_until REAL,
 removal_prior_state TEXT CHECK(removal_prior_state IN ('set','unknown')), collect_at REAL
);
CREATE INDEX IF NOT EXISTS chq_ready ON channel_requests(epoch,state,created);
CREATE INDEX IF NOT EXISTS chq_due ON channel_requests(epoch,state,deadline);
CREATE TABLE IF NOT EXISTS channel_epochs (epoch TEXT PRIMARY KEY, binding TEXT NOT NULL, instance TEXT NOT NULL,
 subject TEXT NOT NULL, device TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS channel_identity (singleton INTEGER PRIMARY KEY CHECK(singleton=1), incarnation TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS chq_attempt ON channel_requests(epoch,item_id,operation,generation DESC);
CREATE INDEX IF NOT EXISTS chq_item_history ON channel_requests(item_id,generation DESC);
CREATE INDEX IF NOT EXISTS chq_item_undisposed ON channel_requests(item_id)
 WHERE ended IS NULL OR continuation NOT IN ('sent','consumed','none');
CREATE TABLE IF NOT EXISTS channel_items (
 id TEXT PRIMARY KEY, epoch TEXT NOT NULL, instance_id TEXT NOT NULL,
 subject TEXT NOT NULL, device_id TEXT NOT NULL, capability TEXT NOT NULL,
 args TEXT NOT NULL, state TEXT NOT NULL, updated REAL NOT NULL, last_removal INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS chi_device ON channel_items(epoch,capability,state,updated);
CREATE TABLE IF NOT EXISTS channel_pushes (device_id TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS chp_budget ON channel_pushes(device_id,at);
"""


def install_mixed_queue_objects(db):
    # A schedule-only store can already own the old object names. Distinct partial indexes
    # preserve its old plans; the single disposition trigger covers both families.
    db.execute('CREATE INDEX IF NOT EXISTS chq_retiring_mixed ON channel_requests(epoch) WHERE ' + _RETIRING)
    db.execute("CREATE INDEX IF NOT EXISTS chq_callback_ready_mixed ON channel_requests(epoch,ended,id) "
               "WHERE ended IS NOT NULL AND continuation IN ('pending','claimed')")
    db.execute('DROP TRIGGER IF EXISTS chq_disposition')
    db.execute("""CREATE TRIGGER IF NOT EXISTS chq_disposition_mixed AFTER UPDATE OF ended,continuation ON channel_requests
                WHEN NEW.collect_at IS NULL AND NEW.ended IS NOT NULL AND NEW.continuation IN ('sent','consumed','none')
                BEGIN UPDATE channel_requests SET collect_at=max(NEW.ended, CAST(strftime('%s','now') AS REAL))+604800
                WHERE id=NEW.id AND epoch=NEW.epoch AND device_id=NEW.device_id
                  AND instance_id=NEW.instance_id AND subject=NEW.subject; END""")


def install(store: MobileStore) -> str:
    # Same protected file as Health; predecessor uses named tables, never these.
    # No change to private user_version or to the shape consulted by old writers.
    with store.transaction() as db:
        for sql in SCHEMA.split(";"):
            if sql.strip():
                db.execute(sql)
        columns = {column[1] for column in db.execute('PRAGMA table_info(channel_requests)')}
        if 'invocation_metadata' not in columns:
            db.execute('ALTER TABLE channel_requests ADD COLUMN invocation_metadata TEXT')
        if 'lease_until' not in columns:
            db.execute('ALTER TABLE channel_requests ADD COLUMN lease_until REAL')
        if 'removal_prior_state' not in columns:
            db.execute('ALTER TABLE channel_requests ADD COLUMN removal_prior_state TEXT')
        if 'collect_at' not in columns:
            db.execute('ALTER TABLE channel_requests ADD COLUMN collect_at REAL')
        item_columns = {col[1] for col in db.execute('PRAGMA table_info(channel_items)')}
        if 'last_removal' not in item_columns:
            db.execute('ALTER TABLE channel_items ADD COLUMN last_removal INTEGER NOT NULL DEFAULT 0')
        if 'origin_intent' not in item_columns:
            db.execute('ALTER TABLE channel_items ADD COLUMN origin_intent TEXT')
            db.execute('ALTER TABLE channel_items ADD COLUMN origin_session TEXT')
            db.execute('ALTER TABLE channel_items ADD COLUMN origin_request TEXT')
        if 'legacy_identifier' not in item_columns:
            db.execute('ALTER TABLE channel_items ADD COLUMN legacy_identifier TEXT')
            # Released creates were not unique by intent. Only new channel creates
            # are unique; ensure still searches *all* live siblings under its writer.
            db.execute('DROP INDEX IF EXISTS chi_origin')
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS chi_origin ON channel_items(origin_intent) "
                   "WHERE legacy_identifier IS NULL AND origin_intent IS NOT NULL AND state IN ('pending','set','unknown','canceling')")
        db.execute(f"CREATE INDEX IF NOT EXISTS chi_ensure_ranked ON channel_items(origin_intent,{_ENSURE_ORDER}) "
                   "WHERE state!='absent'")
        db.execute('CREATE INDEX IF NOT EXISTS chq_collect ON channel_requests(collect_at,id) WHERE collect_at IS NOT NULL')
        install_mixed_queue_objects(db)
        db.execute('INSERT OR IGNORE INTO channel_identity VALUES (1,?)', (secrets.token_hex(16),))
        return db.execute('SELECT incarnation FROM channel_identity WHERE singleton=1').fetchone()[0]


def marker_identity(marker):
    try:
        expected = json.loads(marker)
        _need(_HEX32.fullmatch(expected))
        return expected
    except (ValueError, TypeError, RecursionError):
        raise MobileError('private_storage_unavailable', 503) from None


@contextmanager
def snapshot(marker, *, source=None):
    """Non-creating, non-migrating queue snapshot for hints. Never open MobileStore here."""
    expected = marker_identity(marker)
    path = existing_mobile_store_path(source=source)
    if path is None:
        raise MobileError('private_storage_unavailable', 503)
    try:
        with closing(open_mobile_reader(path, source=source)) as db:
            db.row_factory = sqlite3.Row
            if not db.in_transaction:
                db.execute('BEGIN')
            require_incarnation(db, expected)
            yield db
    except sqlite3.Error:
        raise MobileError('private_storage_unavailable', 503) from None


def require_incarnation(db, expected):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                                        "('channel_identity','channel_items','channel_requests','channel_pushes')")}
    row = db.execute('SELECT incarnation FROM channel_identity WHERE singleton=1').fetchone() if len(tables) == 4 else None
    if not row or row[0] != expected:
        raise MobileError('private_storage_unavailable', 503)


@dataclass(frozen=True)
class Target:
    epoch: str
    device_id: str
    name: str
    instance: str
    subject: str
    grant_revision: int
    binding: str = ''


    @property
    def work_scope(self):
        return self.epoch, self.device_id, self.instance, self.subject


def _row_scope(row):
    return row['epoch'], row['device_id'], row['instance_id'], row['subject']


def _work_key(row):
    return (row['id'], *_row_scope(row))


def update_request(db, row, assignments, values=(), *, guard='', guard_args=()):
    """Write only the decoded, admitted request. SQL fragments are static caller-owned clauses."""
    sql = f'UPDATE channel_requests SET {assignments} WHERE {_WORK_KEY}'
    if guard:
        sql += ' AND ' + guard
    result = db.execute(sql, (*values, *_work_key(row), *guard_args))
    if not guard:
        _need(result.rowcount == 1)


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


_HEX32 = re.compile('[0-9a-f]{32}')
_DIGEST = re.compile('[0-9a-f]{64}')
_REQUEST_ID = re.compile(r'dreq_[0-9a-f]{32}|ssr_(?:[A-Za-z0-9_-]{24}|[0-9a-f]{32})')
_LEASE = re.compile(r'[A-Za-z0-9_-]{43}|ssl_[A-Za-z0-9_-]{32}')
_TERMINAL = {'done', 'failed', 'declined', 'expired', 'canceled'}


def _need(ok):
    if not ok:
        raise MobileError('private_storage_unavailable', 503)


def _object(raw):
    def unique(pairs):
        fields = dict(pairs)
        _need(len(fields) == len(pairs))
        return fields

    _need(isinstance(raw, str))  # never coerce SQLite BLOBs
    value = json.loads(raw, object_pairs_hook=unique)
    _need(isinstance(value, dict))
    _json(value).encode()  # reject nonfinite numbers and unpaired surrogates
    return value


def _stamp(value):
    _need(type(value) in (int, float) and math.isfinite(value) and value >= 0)
    _instant(value)  # must also be representable on the wire


def _schedule_args(args):
    object_fields(args, {'title', 'fire_at', 'time_zone'})
    text(args['title'])
    timezone_name(args['time_zone'])
    stamp = datetime.fromisoformat(text(args['fire_at']).replace('Z', '+00:00'))
    _need(stamp.tzinfo and stamp.astimezone(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z') == args['fire_at'])


def _decode_item(row, args):
    text(row['id'])  # copied OS operation ids are not necessarily generated dreq_ ids
    _need(row['capability'] in {'alarm', 'reminder'} and row['state'] in {'pending', 'set', 'canceling', 'unknown', 'absent', 'unmanaged'})
    if row['legacy_identifier'] is not None:
        from storage import device_legacy_schedule_evidence as evidence
        try:
            evidence.identifier(row['legacy_identifier'], 'systemIdentifier')
            evidence.schedule_args(args)
        except evidence.BAD_VALUE:
            raise MobileError('private_storage_unavailable', 503) from None
    else:
        _schedule_args(args)
    _stamp(row['updated'])
    _need(type(row['last_removal']) is int and row['last_removal'] >= 0)
    if row['origin_session'] is not None or row['origin_intent'] is not None:
        text(row['origin_session'])
        _need(_DIGEST.fullmatch(row['origin_intent']))
    if row['origin_request'] is not None:
        _need(row['origin_session'] is not None)
        facts = _object(row['origin_request'])
        object_fields(facts, {'id', 'operation', 'capability', 'device_id', 'device', 'state', 'notified', *args}, {'reason'})
        _need(_REQUEST_ID.fullmatch(facts['id']) and (facts['id'].startswith('ssr_') or facts['id'] == row['id']))
        _need((facts['operation'], facts['capability'], facts['device_id']) ==
              (row['capability'] + '.create', row['capability'], row['device_id']))
        _need(facts['state'] in _TERMINAL and type(facts['notified']) is bool and all(facts[k] == v for k, v in args.items()))
        text(facts['device'])
        if 'reason' in facts:
            text(facts['reason'])


def _decode_request(row, args):
    op = row['operation']
    _need((_REQUEST_ID.fullmatch(row['id']) or (op in wire.HEALTH and re.fullmatch('mreq_[0-9a-f]{32}', row['id'])))
          and _HEX32.fullmatch(row['callback_run']))
    _need(op in wire.SCHEDULE | wire.HEALTH and row['state'] in {*PENDING, *_TERMINAL})
    _need((row['state'] in PENDING) == (row['ended'] is None))
    text(row['device_name'])
    for k in ('session_id', 'reason'):
        if row[k] is not None:
            text(row[k])
    for k, pattern in [('lease_token', _LEASE), ('waiter', _HEX32), ('dedup', _DIGEST)]:
        if row[k] is not None:
            _need(pattern.fullmatch(row[k]))
    _need(row['continuation'] in {'none', 'pending', 'claimed', 'sent', 'consumed'})
    _need(row['session_id'] is not None or row['continuation'] in {'none', 'consumed'})
    _need(row['removal_prior_state'] in {None, 'set', 'unknown'})
    _need(type(row['generation']) is int and 1 <= row['generation'] < 2**31)
    for k in ('notified', 'alert_reserved'):
        _need(type(row[k]) is int and row[k] in (0, 1))
    for k in ('created', 'deadline'):
        _stamp(row[k])
    for k in ('lease_until', 'ended', 'waiter_until', 'collect_at'):
        if row[k] is not None:
            _stamp(row[k])
    if row['invocation_metadata'] is not None:  # nullable on pre-metadata rows
        _object(row['invocation_metadata'])
    if op in wire.SCHEDULE:
        text(row['item_id'])
        _need(row['grant_revision'] is None)
        if op.endswith('.create'):
            _need(row['generation'] == 1)
            _schedule_args(args)
            _need(row['id'].startswith('ssr_') or row['id'] == row['item_id'])
        else:
            _need(args == {'purpose': 'user'})
    else:
        _need(row['item_id'] is None and type(row['grant_revision']) is int and row['grant_revision'] >= 0)
        keys = {'metrics', 'confirmed_metrics'} if op == 'health.connect' else {'metrics'}
        object_fields(args, keys)
        for k in keys:
            _need(isinstance(args[k], list) and len(set(args[k])) == len(args[k]) and set(args[k]) <= set(METRICS))
    if row['collect_at'] is not None:
        _need(row['ended'] is not None and row['continuation'] in {'none', 'consumed', 'sent'})
    _need(row['state'] not in {'done', 'failed', 'declined'} or row['receipt'] is not None)
    if row['receipt'] is not None:
        _need(row['lease_token'] is not None)
        saved = _object(row['receipt'])
        if op in wire.SCHEDULE:
            # Cancel args live on the item; native result also checks those under the same writer.
            canonical = wire.parse_schedule_receipt(saved)
            schedule = args if op.endswith('.create') else {'fire_at': canonical['fireAt'], 'time_zone': canonical['timeZone']}
            _, state, _ = wire.schedule_outcome(row, schedule, canonical)
        else:
            _, state, _ = wire.health_outcome(row, args, saved, recent_acked=True, settled=True)
        _need(row['state'] == state or (row['state'] == 'canceled' and op.endswith('.create')))


def _in_scope(row, instance, subject, device_id):
    for k, expected in [('instance_id', instance), ('subject', subject), ('device_id', device_id)]:
        if text(row[k]) != expected and expected is not None:
            return False
    return True


def decode_row(row: sqlite3.Row, *, instance=None, subject=None, device_id=None, epoch=None) -> sqlite3.Row | None:
    """Validate a full request/item before use. Positive foreign scope reveals no other evidence."""
    try:
        if not _in_scope(row, instance, subject, device_id):
            return None
        _need(_HEX32.fullmatch(row['epoch']))
        if epoch is not None:
            _need(_HEX32.fullmatch(epoch))
            if row['epoch'] != epoch:
                return None
        args = _object(row['args'])
        if 'operation' in row.keys():
            _decode_request(row, args)
        else:
            _decode_item(row, args)
        return row
    except (MobileError, ValueError, TypeError, IndexError, KeyError, OverflowError, OSError, RecursionError):
        raise MobileError('private_storage_unavailable', 503) from None


def _rows(db, sql, params, **scope):
    try:
        for raw in db.execute(sql, params):
            row = decode_row(raw, **scope)
            if row is not None:
                yield row
    except sqlite3.Error:
        raise MobileError('private_storage_unavailable', 503) from None


def _exact(db, table, key, scope):
    # Fetch only scope first on a scoped lookup. sqlite3 eagerly materializes
    # TEXT, so even selecting a foreign receipt with damaged UTF-8 can throw
    # before decode_row would have a chance to suppress it. Both reads are on
    # the caller's single transaction and are keyed by the immutable id.
    identity = tuple(scope.get(k) for k in ('instance', 'subject', 'device_id'))
    if any(v is not None for v in identity):
        try:
            row = db.execute(f'SELECT instance_id,subject,device_id FROM {table} WHERE id=?', (key,)).fetchone()
            if row is None or not _in_scope(row, *identity):
                return None
        except (sqlite3.Error, MobileError):
            raise MobileError('private_storage_unavailable', 503) from None
    return next(_rows(db, f'SELECT * FROM {table} WHERE id=?', (key,), **scope), None)


def find_request(db, request_id: str, **scope) -> sqlite3.Row | None:
    """Exact immutable id first; absent and well-formed foreign rows both return None."""
    return _exact(db, 'channel_requests', request_id, scope)


def find_item(db, item_id: str, **scope) -> sqlite3.Row | None:
    return _exact(db, 'channel_items', item_id, scope)


def _scope(target):
    return dict(instance=target.instance, subject=target.subject, device_id=target.device_id, epoch=target.epoch)


def public(row) -> dict:
    schedule = {}
    if row['operation'] in {'alarm.create', 'reminder.create'}:
        args = json.loads(row['args'])
        schedule = {field: args[field] for field in ('title', 'fire_at', 'time_zone')}
    if 'item_state' in row.keys():
        schedule['item_state'] = row['item_state']
    return {**schedule, "id": row["id"], "operation": row["operation"], "capability": row["operation"].split(".")[0],
            "device_id": row["device_id"], "device": row["device_name"], "state": row["state"],
            "notified": bool(row["notified"]), **({"reason": row["reason"]} if row["reason"] else {})}


def lookup(db, epoch: str, request_id: str, **scope):
    row = find_request(db, request_id, epoch=epoch, **scope)
    if row is None:
        raise MobileError("request_not_found", 404)
    return row


def _related_item(db, row):
    item = find_item(db, row['item_id'])
    if item is not None:
        _need(all(item[k] == row[k] for k in ('epoch', 'instance_id', 'subject', 'device_id')) and
              item['capability'] == row['operation'].partition('.')[0])
    return item


def _end(db, row, state, reason, now, *, consume=False, os_identifier=None):
    if row['item_id'] is not None:
        _need(_related_item(db, row) is not None)
    update_request(db, row, "state=?,reason=?,ended=?,dedup=NULL,"
                   "continuation=CASE WHEN ? THEN 'consumed' ELSE continuation END", (state, reason, now, consume))
    if row["item_id"] is None:
        return
    removal = row["operation"].endswith(".cancel")
    if removal:
        if state == 'expired' or (state == 'canceled' and not row['lease_token']):
            # No durable admission: expiry/withdrawal cannot alter known OS state.
            item_state = 'set' if row['removal_prior_state'] == 'set' else 'unknown'
        elif state == 'failed' and reason == 'item_not_managed':
            item_state = 'unmanaged'  # exact negative ledger answer, not proof of removal from the OS
        else:
            item_state = 'absent' if state == 'done' else 'unknown'
    else:
        uncertain = (state == 'canceled' and row['lease_token']) or (state != 'done' and os_identifier)
        item_state = 'set' if state == 'done' else 'unknown' if uncertain else 'absent'
    item_key = (row['item_id'], *_row_scope(row))
    _need(db.execute(f'UPDATE channel_items SET state=?,updated=? WHERE {_WORK_KEY}',
                     (item_state, now, *item_key)).rowcount == 1)
    if not removal:
        # Retain only the projection needed to answer an ensure after history GC.
        final = public(lookup(db, row['epoch'], row['id']))
        db.execute(f'UPDATE channel_items SET origin_request=? WHERE {_WORK_KEY} AND origin_session IS NOT NULL',
                   (_json(final), *item_key))


def expire(db, target: Target, now, *, schedule_only=False, health_only=False):
    scope = (" AND operation IN ('alarm.create','reminder.create','alarm.cancel','reminder.cancel')" if schedule_only else
             " AND operation IN ('health.connect','health.refresh')" if health_only else '')
    rows = list(_rows(db, f"SELECT * FROM channel_requests WHERE {_WORK_SCOPE} AND state IN (?,?) AND deadline<=? "
                      "AND (lease_token IS NULL OR item_id IS NULL)" + scope, (*target.work_scope, *PENDING, now)))
    for row in rows:
        _end(db, row, "expired", "deadline_elapsed", now)
    return len(rows)


def _enqueue(db, target, operation, args, session, now, deadline, *, request_id, item_id, generation,
             dedup=None, waiter=None, waiter_until=None, removal_prior_state=None, metadata=None):
    db.execute('INSERT OR IGNORE INTO channel_epochs VALUES (?,?,?,?,?)',
               (target.epoch, target.binding, target.instance, target.subject, target.device_id))
    db.execute("INSERT INTO channel_requests (id,epoch,device_id,device_name,instance_id,subject,operation,"
               "item_id,generation,session_id,invocation_metadata,args,dedup,grant_revision,state,created,deadline,callback_run,"
               "continuation,waiter,waiter_until,removal_prior_state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'waiting_for_device',?,?,?,?,?,?,?)",
               (request_id, target.epoch, target.device_id, target.name, target.instance, target.subject, operation,
                item_id, generation, session, _json(metadata or {}), _json(args), dedup, target.grant_revision if item_id is None else None,
                now, deadline, secrets.token_hex(16), "pending" if session else "none", waiter, waiter_until, removal_prior_state))
    return lookup(db, target.epoch, request_id)


def _direct(predicate):
    return predicate()


def pending_health_at_revision(db, target, operation, revision):
    """Read the exact link's pending Health requests of one operation at a revision."""
    return list(_rows(db, f"SELECT * FROM channel_requests WHERE {_WORK_SCOPE} AND state IN (?,?) "
                      "AND operation=? AND grant_revision=? ORDER BY created,id",
                      (*target.work_scope, *PENDING, operation, revision), **_scope(target)))


def pending_connects_at_revision(db, target, revision):
    """Read the exact link's pending offers through the normal queue decoder."""
    return pending_health_at_revision(db, target, 'health.connect', revision)


def request_dedup(target, operation, args, session):
    if not session:
        return None
    identity = [target.binding, target.instance, target.subject, target.device_id, target.epoch, session, operation, args]
    if operation in wire.HEALTH:
        # A pending request bound to a retired revision cannot satisfy a new
        # caller or collide with a freshly presented connect on the same phone.
        identity.append(target.grant_revision)
    return hashlib.sha256(_json(identity).encode()).hexdigest()


def with_item_state(request, item):
    """One public projection for a create and its independently changing item."""
    if item and item['state'] in ('unknown', 'canceling', 'unmanaged'):
        return {**dict(request), 'item_state': 'unknown' if item['state'] == 'unmanaged' else item['state']}
    return request


def retained_create(item, target):
    """The terminal request witness stays private; a managed legacy item has one actionable public ID."""
    _need(item['origin_request'] is not None)
    facts = json.loads(item['origin_request'])
    return with_item_state(dict(id=item['id'] if item['legacy_identifier'] is not None else facts['id'],
                operation=facts['operation'], device_id=target.device_id, device_name=facts['device'], state=facts['state'],
                reason=facts.get('reason'), notified=facts['notified'], args=item['args'], session_id=item['origin_session'],
                continuation='none', waiter=None), item)


def _create_decision(db, target, operation, args, session, now):
    managed = operation.endswith('.create') and session is not None
    dedup = request_dedup(target, operation, args, session)
    if managed:
        match = next(_rows(db, "SELECT * FROM channel_items WHERE origin_intent=? AND state!='absent' "
                           f"ORDER BY {_ENSURE_ORDER} LIMIT 1", (dedup,)), None)
        if match:
            _need(all(match[k] == v for k, v in _target_fields(target).items()) and match['origin_session'] == session and
                  match['capability'] == operation.partition('.')[0] and json.loads(match['args']) == args)
            old = _item_attempts(db, match).get(operation)
            if old is not None:
                _need(old['session_id'] == session and json.loads(old['args']) == args)
            if old is None:
                # Never recreate just because the seven-day request history was collected.
                old = retained_create(match, target)
            return with_item_state(old, match), dedup, None
    old = next(_rows(db, 'SELECT * FROM channel_requests WHERE dedup=?', (dedup,)), None)
    if old:
        _need(all(old[k] == v for k, v in _target_fields(target).items()) and old['operation'] == operation and
              old['session_id'] == session and json.loads(old['args']) == args)
        if managed:
            _need(_related_item(db, old) is not None)
        return old, dedup, None
    return None, dedup, new_deadline(operation, args, now)


def new_deadline(operation, args, now):
    deadline = now + (900 if operation == 'health.refresh' else 86400)
    if operation.endswith('.create'):
        deadline = min(deadline, datetime.fromisoformat(args['fire_at'].replace('Z', '+00:00')).timestamp())
        if deadline <= now:
            raise MobileError('fire_time_in_past', 409)
    return deadline


def create(db, target: Target, operation: str, args: dict, session: str | None, now: float,
           *, waiter=None, waiter_until=None, check=_direct, metadata=None):
    if operation not in {'alarm.create', 'reminder.create', 'health.connect', 'health.refresh'}:
        raise MobileError('invalid_operation')
    expire(db, target, now, schedule_only=operation in wire.SCHEDULE, health_only=operation in wire.HEALTH)
    old, dedup, deadline = check(lambda: _create_decision(db, target, operation, args, session, now))
    if old is not None:
        return old, False
    rid = 'dreq_' + secrets.token_hex(16)
    item = None
    if operation.endswith('.create'):
        item = rid
        db.execute("INSERT INTO channel_items (id,epoch,instance_id,subject,device_id,capability,args,state,updated,origin_intent,origin_session) "
                   "VALUES (?,?,?,?,?,?,?,'pending',?,?,?)",
                   (item, target.epoch, target.instance, target.subject, target.device_id, operation.split(".")[0],
                    _json(args), now, dedup, session))
    return _enqueue(db, target, operation, args, session, now, deadline, request_id=rid, item_id=item,
                    generation=1, metadata=metadata, dedup=dedup, waiter=waiter, waiter_until=waiter_until), True


def _target_fields(target):
    return dict(instance_id=target.instance, subject=target.subject, device_id=target.device_id, epoch=target.epoch)


def _item_attempts(db, item):
    # A create is generation 1; the latest removal is the highest generation.
    # Read both by immutable item id, even for copied attempts, without scanning
    # seven days of superseded attempts or filtering malformed verbs/epochs away.
    latest = {}
    sql = ('SELECT * FROM channel_requests WHERE item_id=? AND generation IN '
           '(1,(SELECT MAX(generation) FROM channel_requests WHERE item_id=?))')
    for row in _rows(db, sql, (item['id'], item['id'])):
        _need(all(row[k] == item[k] for k in ('epoch', 'instance_id', 'subject', 'device_id')) and
              row['operation'].partition('.')[0] == item['capability'])
        op = row['operation']
        if op not in latest or latest[op]['generation'] < row['generation']:
            latest[op] = row
    return latest


def _cancel_decision(db, target, capability, item_id):
    item = find_item(db, item_id, **_scope(target))
    if not item or item['capability'] != capability:
        raise MobileError("item_not_found", 404)
    attempts = _item_attempts(db, item)
    create_row = attempts.get(capability + '.create')
    prev = attempts.get(capability + '.cancel')
    if item['state'] == 'unmanaged':
        if prev and prev['state'] == 'failed' and prev['reason'] == 'item_not_managed':
            return item, None, prev, prev  # existing failed request even if its reply was lost
        raise MobileError('item_not_found', 404)  # history collected, but still do not enqueue
    active_create = create_row if create_row and create_row['state'] in PENDING else None
    reuse = prev if prev and (prev['state'] in PENDING or prev['state'] == 'done') else None
    if item['state'] == 'absent' and not reuse and not (active_create and not active_create['lease_token']):
        raise MobileError('item_not_found', 404)
    return item, active_create, prev, reuse


def cancel_item(db, target, capability, item_id, session, now, *, check=_direct, metadata=None):
    expire(db, target, now, schedule_only=True)
    item, create_row, prev, reuse = check(lambda: _cancel_decision(db, target, capability, item_id))
    if create_row:
        _end(db, create_row, 'canceled', 'withdrawn', now, consume=bool(session and session == create_row['session_id']))
        if not create_row['lease_token']:
            return lookup(db, target.epoch, create_row['id']), False
    if reuse:
        return reuse, False
    op = capability + '.cancel'
    generation = max(item['last_removal'], prev['generation'] if prev else 0) + 1
    _need(db.execute(f"UPDATE channel_items SET state='canceling',updated=?,last_removal=? WHERE {_WORK_KEY}",
                     (now, generation, *_work_key(item))).rowcount == 1)
    return _enqueue(db, target, op, {"purpose": "user"}, session, now, now + 86400,
                    request_id="dreq_" + secrets.token_hex(16), item_id=item_id,
                    generation=generation, metadata=metadata,
                    removal_prior_state='set' if item['state'] == 'set' else 'unknown'), True


def withdraw(db, target, rid, session, now, *, check=_direct, metadata=None):
    def read():
        return lookup(db, target.epoch, rid, instance=target.instance, subject=target.subject, device_id=target.device_id)

    def decision():
        row = read()
        if row['state'] in PENDING and row['operation'].endswith('.cancel') and row['lease_token']:
            raise MobileError('removal_in_flight', 409)
        return row
    operation = check(read)['operation']
    expire(db, target, now, schedule_only=operation in wire.SCHEDULE, health_only=operation in wire.HEALTH)
    row = check(decision)
    if row["state"] not in PENDING:
        return {"request": public(row)}
    if row["operation"].endswith(".create"):
        cleanup, _ = cancel_item(db, target, row["operation"].split(".")[0], row["item_id"], session, now, check=check, metadata=metadata)
        extra = {"cleanup_request": public(cleanup)} if cleanup["id"] != rid else {}
    else:
        _end(db, row, "canceled", "withdrawn", now, consume=bool(session and session == row["session_id"]))
        extra = {}
    return {"request": public(lookup(db, target.epoch, rid)), **extra}


def items(db, target, capability, now):
    expire(db, target, now, schedule_only=True)
    return [{"id": row["id"], "capability": capability, "device_id": target.device_id,
             "state": row["state"], **json.loads(row["args"])} for row in _rows(db,
        "SELECT * FROM channel_items WHERE epoch=? AND capability=? AND state NOT IN ('absent','unmanaged') "
        "ORDER BY updated DESC,id", (target.epoch, capability), **_scope(target))]


def _instant(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def candidates(db, target, *, allow_create, exclude, request_id=None):
    """Read only. In particular, do not expire work or filter unreconciled grant revisions."""
    # A request-id poll must classify that exact row even if its stored epoch/state
    # would otherwise keep it out of the ready index.
    if request_id is not None:
        exact = find_request(db, request_id, **_scope(target))
        candidates = (exact,) if exact is not None and exact['state'] in PENDING else ()
    else:
        sql = ('SELECT * FROM channel_requests WHERE epoch=? AND state IN (?,?) '
               "ORDER BY (operation IN ('alarm.cancel','reminder.cancel')) DESC,(lease_token IS NOT NULL) DESC,created,id")
        candidates = _rows(db, sql, (target.epoch, *PENDING), **_scope(target))
    for row in candidates:
        if (not allow_create and not row['operation'].endswith('.cancel')) or row['lease_token'] in exclude:
            continue
        yield row


def claim(db, target, now, *, allow_create, exclude, request_id=None, allowed, schedule_only=False, health_only=False,
          first_lease=None, select_head=None):
    expire(db, target, now, schedule_only=schedule_only, health_only=health_only)
    rows = candidates(db, target, allow_create=allow_create, exclude=exclude, request_id=request_id)
    if select_head is not None:
        head = select_head(rows)  # one mixed selection after this family's expiry, never skip to a successor
        rows = (head,) if head is not None else ()
    for row in rows:
        if (schedule_only and row['operation'] not in wire.SCHEDULE) or (health_only and row['operation'] not in wire.HEALTH):
            continue
        if row['item_id'] is None and row['grant_revision'] != target.grant_revision:
            continue
        if not allowed(row):
            continue
        token = row["lease_token"] or secrets.token_urlsafe(32)
        # Before the split, the persisted attempt deadline was also the
        # lease timestamp shown to its holder. Preserve that value on recovery.
        lease_until = row['lease_until'] if row['lease_until'] is not None else row['deadline']
        if not row['lease_token']:
            if first_lease is not None:
                first_lease(row['deadline'])
            lease_until = now + LEASE_SECONDS
            update_request(db, row, 'lease_token=?, lease_until=?', (token, lease_until))
        return {"requests": [{**{k: row[k] for k in ("id", "operation", "item_id", "instance_id", "device_id",
                                                      "session_id", "generation")}, "link_epoch": target.epoch,
                              "lease_token": token, "deadline_at": _instant(row["deadline"]),
                              "lease_expires_at": _instant(lease_until), "args": json.loads(row["args"])}]}
    return {"requests": []}


def leased(db, target, rid, token, now, *, schedule_only=False):
    expire(db, target, now, schedule_only=schedule_only)
    return require_lease(db, target, rid, token)


def _matches_lease(row, token):
    return (isinstance(token, str) and token.isascii() and row['lease_token'] is not None
            and secrets.compare_digest(row['lease_token'], token))


def require_lease(db, target, rid, token):
    row = lookup(db, request_id=rid, **_scope(target))
    if not _matches_lease(row, token):
        raise MobileError('claim_mismatch', 409)
    return row


def require_result_lease(row, data):
    """Only a committed, scoped row can tell the phone to discard a stale receipt."""
    same_attempt = all(row[k] == data[k] for k in ('id', 'operation', 'item_id', 'generation'))
    if not _matches_lease(row, data['lease_token']):
        if same_attempt and row['state'] in _TERMINAL:
            raise MobileError('request_terminal', 410)
        raise MobileError('claim_mismatch', 409)
    if not same_attempt:
        raise MobileError('receipt_mismatch', 409)


def due_health(db, target, now):
    return next(_rows(db, f'SELECT * FROM channel_requests WHERE {_WORK_SCOPE} AND state IN (?,?) '
                      "AND deadline<=? AND operation IN ('health.connect','health.refresh') LIMIT 1",
                      (*target.work_scope, *PENDING, now), **_scope(target)), None)


def next_deadline(db, epoch, *, health=None):
    """Health expires even when leased. Only schedule has sticky post-deadline recovery."""
    family = {True: ' AND item_id IS NULL', False: ' AND item_id IS NOT NULL', None: ''}[health]
    return db.execute("SELECT MIN(deadline) FROM channel_requests WHERE epoch=? AND state IN (?,?) "
                      "AND (lease_token IS NULL OR item_id IS NULL)" + family, (epoch, *PENDING)).fetchone()[0]


def collection_due(db):
    return db.execute('SELECT MIN(collect_at) FROM channel_requests WHERE collect_at IS NOT NULL').fetchone()[0]


def collect(db, now):
    rows = list(_rows(db, 'SELECT * FROM channel_requests WHERE collect_at IS NOT NULL AND collect_at<=? '
                      'ORDER BY collect_at,id LIMIT 100', (now,)))
    for row in rows:
        item = _related_item(db, row)  # already gone after positive retirement is fine
        if (item is not None and item['origin_session'] is not None and item['state'] != 'absent'
                and row['operation'].endswith('.create')):
            # This delete will make the retained origin projection the only
            # evidence for a future ensure. Do not remove its source first.
            _need(item['origin_request'] is not None)
            facts = json.loads(item['origin_request'])
            _need(item['origin_session'] == row['session_id'] and facts['id'] == row['id'] and
                  facts['state'] == row['state'] and facts.get('reason') == row['reason'])
        _need(db.execute(f'DELETE FROM channel_requests WHERE {_WORK_KEY}', _work_key(row)).rowcount == 1)
        if item is not None and item['state'] == 'absent':
            db.execute(f'DELETE FROM channel_items WHERE {_WORK_KEY} AND NOT EXISTS '
                       '(SELECT 1 FROM channel_requests WHERE item_id=?)', (*_work_key(item), item['id']))


def retire(db, confirmed_target, now):
    """Caller holds the registry writer and proved retirement for precisely this scoped target."""
    epoch = confirmed_target['epoch']
    scope = (epoch, confirmed_target['device'], confirmed_target['instance'], confirmed_target['subject'])
    # Keep the bounded index probes; compare the actual selected work, not another hint.
    rows = list(_rows(db, _RETIRE_BATCH, (epoch,)))
    for row in rows:
        _need(_row_scope(row) == scope)
        if row['ended'] is None:
            _end(db, row, 'canceled', 'link_revoked', now, consume=True)
        else:
            update_request(db, row, "continuation='consumed',waiter=NULL,waiter_until=NULL")
    if len(rows) < 100:
        # A retired management epoch cannot address OS items again. Forget
        # detached private labels only; never send an OS removal or delete by device.
        items = list(_rows(db, 'SELECT * FROM channel_items WHERE epoch=? LIMIT 100', (epoch,)))
        for item in items:
            _need(_row_scope(item) == scope)
            # The epoch scan above must have disposed of all live attempts on this
            # item. A broken epoch/verb could have hidden one from that scan.
            remaining = next(_rows(db, "SELECT * FROM channel_requests WHERE item_id=? AND "
                                   "(ended IS NULL OR continuation NOT IN ('sent','consumed','none')) LIMIT 1",
                                   (item['id'],)), None)
            _need(remaining is None)
            _need(db.execute(f'DELETE FROM channel_items WHERE {_WORK_KEY}', _work_key(item)).rowcount == 1)
        if len(items) < 100:
            db.execute('DELETE FROM channel_epochs WHERE epoch=? AND device=? AND instance=? AND subject=? AND binding=?',
                       (*scope, confirmed_target['binding']))


def claim_callback(db, row, now, *, waiter_status):
    """Arbitrate under the private writer. Retry a claimed callback with the same run ID."""
    if row['state'] in PENDING or row['continuation'] not in {'pending', 'claimed'} or not row['session_id']:
        return False
    if row['waiter']:
        status = waiter_status(row['waiter'])
        if status == 'held' or (status != 'free' and now < (row['waiter_until'] or now)):
            return False
    update_request(db, row, "continuation='claimed',waiter=NULL,waiter_until=NULL")
    return True


def check_settlement(row, receipt):
    """Read-only: suitable for re-evaluation after tentative operation writes roll back."""
    encoded = _json(receipt)
    if row['receipt'] is not None:
        # The row decoder already verified the saved receipt against this attempt.
        # Compare its contents, not incidental JSON whitespace or key order.
        saved = json.loads(row['receipt'])
        if row['operation'] in wire.SCHEDULE:
            saved = wire.parse_schedule_receipt(saved)
        if _json(saved) != encoded:
            raise MobileError("receipt_conflict", 409)
    elif not (row['state'] in PENDING or (row['state'] == 'canceled' and row['operation'].endswith('.create'))):
        raise MobileError('request_terminal', 410)
    return encoded


def settle(db: sqlite3.Connection, row, *, receipt: dict, state: str, reason: str | None, now: float):
    encoded = check_settlement(row, receipt)
    if row['receipt'] is None:
        update_request(db, row, 'receipt=?', (encoded,))
        if row["state"] in PENDING:
            _end(db, row, state, reason, now, os_identifier=receipt.get('systemIdentifier'))
    return {"state": lookup(db, row["epoch"], row["id"])["state"]}
