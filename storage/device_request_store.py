"""Durable, private device intents. The caller holds the registry authority fence.

A lease conveys the right to return evidence, not the right to start an expired
OS write. The create's immutable result is distinct from its item's lifetime.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import secrets
import sqlite3

from core.mobile_health_contract import MobileError
from storage.mobile_store import MobileStore

PENDING = ("waiting_for_device", "waiting_for_user")
LEASE_SECONDS = 60
SCHEMA = """
CREATE TABLE IF NOT EXISTS channel_requests (
 id TEXT PRIMARY KEY, epoch TEXT NOT NULL, device_id TEXT NOT NULL,
 device_name TEXT NOT NULL, instance_id TEXT NOT NULL, subject TEXT NOT NULL,
 operation TEXT NOT NULL, item_id TEXT, generation INTEGER NOT NULL,
 session_id TEXT, args TEXT NOT NULL, dedup TEXT UNIQUE, grant_revision INTEGER,
 state TEXT NOT NULL, reason TEXT, created REAL NOT NULL, deadline REAL NOT NULL,
 lease_token TEXT, lease_until REAL, receipt TEXT, ended REAL, notified INTEGER NOT NULL DEFAULT 0,
 alert_reserved INTEGER NOT NULL DEFAULT 0, callback_run TEXT NOT NULL UNIQUE,
 continuation TEXT NOT NULL, waiter TEXT, waiter_until REAL,
 removal_prior_state TEXT CHECK(removal_prior_state IN ('set','unknown'))
);
CREATE INDEX IF NOT EXISTS chq_ready ON channel_requests(epoch,state,created);
CREATE INDEX IF NOT EXISTS chq_due ON channel_requests(epoch,state,deadline);
CREATE INDEX IF NOT EXISTS chq_callbacks ON channel_requests(continuation,ended);
CREATE INDEX IF NOT EXISTS chq_attempt ON channel_requests(epoch,item_id,operation,generation DESC);
CREATE TABLE IF NOT EXISTS channel_items (
 id TEXT PRIMARY KEY, epoch TEXT NOT NULL, instance_id TEXT NOT NULL,
 subject TEXT NOT NULL, device_id TEXT NOT NULL, capability TEXT NOT NULL,
 args TEXT NOT NULL, state TEXT NOT NULL, updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS chi_device ON channel_items(epoch,capability,state,updated);
CREATE TABLE IF NOT EXISTS channel_pushes (device_id TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS chp_budget ON channel_pushes(device_id,at);
"""


def install(store: MobileStore) -> None:
    # Same protected file as Health; predecessor uses named tables, never these.
    # No change to private user_version or to the shape consulted by old writers.
    with store.transaction() as db:
        for sql in SCHEMA.split(";"):
            if sql.strip():
                db.execute(sql)
        columns = {column[1] for column in db.execute('PRAGMA table_info(channel_requests)')}
        if 'lease_until' not in columns:
            db.execute('ALTER TABLE channel_requests ADD COLUMN lease_until REAL')
        if 'removal_prior_state' not in columns:
            db.execute('ALTER TABLE channel_requests ADD COLUMN removal_prior_state TEXT')


@dataclass(frozen=True)
class Target:
    epoch: str
    device_id: str
    name: str
    instance: str
    subject: str
    grant_revision: int


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def public(row) -> dict:
    schedule = {}
    if row['operation'] in {'alarm.create', 'reminder.create'}:
        args = json.loads(row['args'])
        schedule = {field: args[field] for field in ('title', 'fire_at', 'time_zone')}
    return {**schedule, "id": row["id"], "operation": row["operation"], "capability": row["operation"].split(".")[0],
            "device_id": row["device_id"], "device": row["device_name"], "state": row["state"],
            "notified": bool(row["notified"]), **({"reason": row["reason"]} if row["reason"] else {})}


def lookup(db, epoch: str, request_id: str):
    row = db.execute("SELECT * FROM channel_requests WHERE id=? AND epoch=?", (request_id, epoch)).fetchone()
    if row is None:
        raise MobileError("request_not_found", 404)
    return row


def _end(db, row, state, reason, now, *, consume=False):
    db.execute("UPDATE channel_requests SET state=?,reason=?,ended=?,dedup=NULL,"
               "continuation=CASE WHEN ? THEN 'consumed' ELSE continuation END WHERE id=?",
               (state, reason, now, consume, row["id"]))
    if row["item_id"] is None:
        return
    removal = row["operation"].endswith(".cancel")
    if removal:
        if state == 'expired':
            # No durable admission: expiry is not evidence about the OS item.
            item_state = 'set' if row['removal_prior_state'] == 'set' else 'unknown'
        else:
            item_state = 'absent' if state == 'done' else 'unknown'
    else:
        item_state = 'set' if state == 'done' else 'unknown' if state == 'canceled' and row['lease_token'] else 'absent'
    db.execute("UPDATE channel_items SET state=?,updated=? WHERE id=? AND epoch=?",
               (item_state, now, row["item_id"], row["epoch"]))


def expire(db, epoch, now, *, schedule_only=False):
    scope = " AND operation IN ('alarm.create','reminder.create','alarm.cancel','reminder.cancel')" if schedule_only else ''
    rows = db.execute("SELECT * FROM channel_requests WHERE epoch=? AND state IN (?,?) AND deadline<=? "
                      "AND (lease_token IS NULL OR item_id IS NULL)" + scope, (epoch, *PENDING, now)).fetchall()
    for row in rows:
        _end(db, row, "expired", "deadline_elapsed", now)


def _enqueue(db, target, operation, args, session, now, deadline, *, request_id, item_id, generation,
             dedup=None, waiter=None, waiter_until=None, removal_prior_state=None):
    db.execute("INSERT INTO channel_requests (id,epoch,device_id,device_name,instance_id,subject,operation,"
               "item_id,generation,session_id,args,dedup,grant_revision,state,created,deadline,callback_run,"
               "continuation,waiter,waiter_until,removal_prior_state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'waiting_for_device',?,?,?,?,?,?,?)",
               (request_id, target.epoch, target.device_id, target.name, target.instance, target.subject, operation,
                item_id, generation, session, _json(args), dedup, target.grant_revision if item_id is None else None,
                now, deadline, secrets.token_hex(16), "pending" if session else "none", waiter, waiter_until, removal_prior_state))
    return lookup(db, target.epoch, request_id)


def create(db, target: Target, operation: str, args: dict, session: str | None, now: float,
           *, waiter=None, waiter_until=None):
    """Args are canonical and capability-checked by the service holding the registry transaction."""
    if operation not in {"alarm.create", "reminder.create", "health.connect", "health.refresh"}:
        raise MobileError("invalid_operation")
    expire(db, target.epoch, now, schedule_only=operation.endswith('.create'))
    dedup = hashlib.sha256(_json([target.epoch, session, operation, args]).encode()).hexdigest() if session else None
    old = db.execute("SELECT * FROM channel_requests WHERE dedup=?", (dedup,)).fetchone()
    if old:
        return old, False
    rid = "dreq_" + secrets.token_hex(16)
    deadline = now + (900 if operation == "health.refresh" else 86400)
    item = None
    if operation.endswith(".create"):
        item = rid
        deadline = min(deadline, datetime.fromisoformat(args["fire_at"].replace("Z", "+00:00")).timestamp())
        if deadline <= now:
            raise MobileError("fire_time_in_past", 409)
        db.execute("INSERT INTO channel_items VALUES (?,?,?,?,?,?,?,'pending',?)",
                   (item, target.epoch, target.instance, target.subject, target.device_id, operation.split(".")[0],
                    _json(args), now))
    return _enqueue(db, target, operation, args, session, now, deadline, request_id=rid, item_id=item,
                    generation=1, dedup=dedup, waiter=waiter, waiter_until=waiter_until), True


def cancel_item(db, target, capability, item_id, session, now):
    expire(db, target.epoch, now, schedule_only=True)
    item = db.execute("SELECT * FROM channel_items WHERE id=? AND epoch=? AND capability=?",
                      (item_id, target.epoch, capability)).fetchone()
    if not item:
        raise MobileError("item_not_found", 404)
    create_row = db.execute("SELECT * FROM channel_requests WHERE epoch=? AND item_id=? AND operation=? LIMIT 1",
                            (target.epoch, item_id, capability + ".create")).fetchone()
    if create_row and create_row["state"] in PENDING:
        _end(db, create_row, "canceled", "withdrawn", now, consume=bool(session and session == create_row["session_id"]))
        if not create_row["lease_token"]:
            return lookup(db, target.epoch, create_row["id"]), False
    op = capability + ".cancel"
    prev = db.execute("SELECT * FROM channel_requests WHERE epoch=? AND item_id=? AND operation=? "
                      "ORDER BY generation DESC LIMIT 1", (target.epoch, item_id, op)).fetchone()
    if prev and (prev["state"] in PENDING or prev["state"] == "done"):
        return prev, False
    if item["state"] == "absent":
        raise MobileError("item_not_found", 404)
    db.execute("UPDATE channel_items SET state='canceling',updated=? WHERE id=?", (now, item_id))
    return _enqueue(db, target, op, {"purpose": "user"}, session, now, now + 86400,
                    request_id="dreq_" + secrets.token_hex(16), item_id=item_id,
                    generation=prev["generation"] + 1 if prev else 1,
                    removal_prior_state='set' if item['state'] == 'set' else 'unknown'), True


def withdraw(db, target, rid, session, now):
    operation = lookup(db, target.epoch, rid)['operation']
    expire(db, target.epoch, now, schedule_only=not operation.startswith('health.'))
    row = lookup(db, target.epoch, rid)
    if row["state"] not in PENDING:
        return {"request": public(row)}
    if row["operation"].endswith(".create"):
        cleanup, _ = cancel_item(db, target, row["operation"].split(".")[0], row["item_id"], session, now)
        extra = {"cleanup_request": public(cleanup)} if cleanup["id"] != rid else {}
    else:
        if row["operation"].endswith(".cancel") and row["lease_token"]:
            raise MobileError("removal_in_flight", 409)
        _end(db, row, "canceled", "withdrawn", now, consume=bool(session and session == row["session_id"]))
        extra = {}
    return {"request": public(lookup(db, target.epoch, rid)), **extra}


def items(db, target, capability, now):
    expire(db, target.epoch, now, schedule_only=True)
    return [{"id": row["id"], "capability": capability, "device_id": target.device_id,
             "state": row["state"], **json.loads(row["args"])} for row in db.execute(
        "SELECT * FROM channel_items WHERE epoch=? AND capability=? AND state IN ('pending','set','canceling','unknown') "
        "ORDER BY updated DESC,id", (target.epoch, capability))]


def _instant(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def claim(db, target, now, *, allow_create, exclude, request_id=None, allowed, schedule_only=False):
    """allowed(row) rechecks current capability/grant and originating Session ACL, under registry lock."""
    expire(db, target.epoch, now, schedule_only=schedule_only)
    params = [target.epoch, *PENDING]
    sql = "SELECT * FROM channel_requests WHERE epoch=? AND state IN (?,?)"
    if request_id is not None:
        sql += " AND id=?"
        params.append(request_id)
    if not allow_create:
        sql += " AND operation IN ('alarm.cancel','reminder.cancel')"
    if exclude:
        sql += " AND (lease_token IS NULL OR lease_token NOT IN (" + ",".join("?" * len(exclude)) + "))"
        params.extend(exclude)
    sql += " ORDER BY (operation IN ('alarm.cancel','reminder.cancel')) DESC,(lease_token IS NOT NULL) DESC,created,id"
    for row in db.execute(sql, params):
        if row['item_id'] is None and row['grant_revision'] != target.grant_revision:
            continue
        if not allowed(row):
            continue
        token = row["lease_token"] or secrets.token_urlsafe(32)
        # Before the split, the persisted attempt deadline was also the
        # lease timestamp shown to its holder. Preserve that value on recovery.
        lease_until = row['lease_until'] if row['lease_until'] is not None else row['deadline']
        if not row['lease_token']:
            lease_until = now + LEASE_SECONDS
            db.execute('UPDATE channel_requests SET lease_token=?, lease_until=? WHERE id=?',
                       (token, lease_until, row['id']))
        return {"requests": [{**{k: row[k] for k in ("id", "operation", "item_id", "instance_id", "device_id",
                                                      "session_id", "generation")}, "link_epoch": target.epoch,
                              "lease_token": token, "deadline_at": _instant(row["deadline"]),
                              "lease_expires_at": _instant(lease_until), "args": json.loads(row["args"])}]}
    return {"requests": []}


def leased(db, target, rid, token, now, *, schedule_only=False):
    expire(db, target.epoch, now, schedule_only=schedule_only)
    row = lookup(db, target.epoch, rid)
    if not isinstance(token, str) or not row["lease_token"] or not secrets.compare_digest(row["lease_token"], token):
        raise MobileError("claim_mismatch", 409)
    return row


def schedule_deadline(db, epoch):
    """Only unclaimed schedule work has a server-enforced admission deadline."""
    return db.execute("SELECT MIN(deadline) FROM channel_requests WHERE epoch=? AND state IN (?,?) "
                      "AND operation IN ('alarm.create','reminder.create','alarm.cancel','reminder.cancel') "
                      "AND lease_token IS NULL", (epoch, *PENDING)).fetchone()[0]


def claim_callback(db, row, now, *, waiter_status):
    """Arbitrate under the private writer. Retry a claimed callback with the same run ID."""
    if row['state'] in PENDING or row['continuation'] not in {'pending', 'claimed'} or not row['session_id']:
        return False
    if row['waiter']:
        status = waiter_status(row['waiter'])
        if status == 'held' or (status != 'free' and now < (row['waiter_until'] or now)):
            return False
    db.execute("UPDATE channel_requests SET continuation='claimed',waiter=NULL,waiter_until=NULL WHERE id=?",
               (row['id'],))
    return True


def settle(db: sqlite3.Connection, row, *, receipt: dict, state: str, reason: str | None, now: float):
    """Called only after the typed receipt and its exact authenticated attempt pass validation."""
    encoded = _json(receipt)
    if row['receipt'] is not None:
        # Historical receipts may use different JSON whitespace or key order.
        # A decoding error is not evidence that a different receipt settled.
        try:
            saved = json.loads(row['receipt'])
            if not isinstance(saved, dict):
                raise ValueError
            saved_encoded = _json(saved)
        except (TypeError, ValueError, RecursionError):
            raise MobileError('private_storage_unavailable', 503) from None
        if saved_encoded != encoded:
            raise MobileError("receipt_conflict", 409)
    elif row["state"] in PENDING or (row["state"] == "canceled" and row["operation"].endswith(".create")):
        db.execute("UPDATE channel_requests SET receipt=? WHERE id=?", (encoded, row["id"]))
        if row["state"] in PENDING:
            _end(db, row, state, reason, now)
    else:
        raise MobileError("request_terminal", 410)
    return {"state": lookup(db, row["epoch"], row["id"])["state"]}
