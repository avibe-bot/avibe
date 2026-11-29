"""Backfill state in the private mobile DB. All updates share the upload transaction."""

from datetime import date, timedelta
import json

from core.mobile_health_contract import MobileError


def install(conn):
    # Keep v2 positional INSERTs and the shipped rollback reader/writer intact.
    if not any(col[1] == "grouping" for col in conn.execute("PRAGMA table_info(accesses)")):
        conn.execute("ALTER TABLE accesses ADD COLUMN grouping TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS devices_health_read ON devices(instance_id,owner_subject,owner)")
    conn.execute("CREATE TABLE IF NOT EXISTS health_history ("
                 "device_id TEXT PRIMARY KEY REFERENCES devices(id), from_day TEXT NOT NULL, "
                 "complete INTEGER NOT NULL DEFAULT 0, seq INTEGER NOT NULL DEFAULT 0)")
    conn.execute("CREATE TABLE IF NOT EXISTS health_history_gaps ("
                 "device_id TEXT NOT NULL REFERENCES health_history(device_id) ON DELETE CASCADE, "
                 "metric TEXT NOT NULL, day TEXT NOT NULL, PRIMARY KEY(device_id,metric,day))")
    # Fires for an old binary too: old consent/link state must never resurrect a cursor.
    conn.execute("CREATE TRIGGER IF NOT EXISTS retire_health_history AFTER UPDATE OF revoked_at,metrics ON devices "
                 "WHEN NEW.revoked_at IS NOT NULL OR NEW.metrics != OLD.metrics BEGIN "
                 "DELETE FROM health_history WHERE device_id=NEW.id; END")


def progress(conn, device_id):
    row = conn.execute("SELECT from_day,complete,seq FROM health_history WHERE device_id=?", (device_id,)).fetchone()
    if row is None:
        return None, 0
    return {"from": row[0], "complete": bool(row[1])}, row[2]


def accept(conn, device_id, payload, now):
    """Fill missing days or promote empty to data; never replace a populated day."""
    state, seq = progress(conn, device_id)
    if payload["device_seq"] <= seq:
        raise MobileError("stale_seq", 409)
    if state is None or state["complete"] or ("window" not in payload and seq != 0):
        raise MobileError("history_conflict", 409)
    start = state["from"]
    if window := payload.get("window"):
        first, last = date.fromisoformat(window["from"]), date.fromisoformat(window["to"])
        if (date.fromisoformat(start) - last).days != 1:
            raise MobileError("history_conflict", 409)
        start = window["from"]
        conn.executemany("INSERT INTO health_days VALUES(?,?,?,?,?) ON CONFLICT(device_id,metric,day) "
                         "DO UPDATE SET item=excluded.item,received_at=excluded.received_at "
                         "WHERE json_extract(health_days.item,'$.availability')='empty' "
                         "AND json_extract(excluded.item,'$.availability')='ok'",
                         ((device_id, item["metric"], item["day"], json.dumps(item, separators=(",", ":"), allow_nan=False), now)
                          for item in payload["items"]))
        conn.executemany("INSERT INTO health_history_gaps VALUES(?,?,?)",
                         ((device_id, failure["metric"], (first + timedelta(days=i)).isoformat())
                          for failure in payload["failures"] for i in range((last - first).days + 1)))
    conn.execute("UPDATE health_history SET from_day=?,complete=?,seq=? WHERE device_id=?",
                 (start, payload["complete"], payload["device_seq"], device_id))
    return {"accepted_seq": payload["device_seq"], "received_at": now,
            "history": {"from": start, "complete": payload["complete"]}}
