"""Private mobile state, deliberately independent of the general state database."""

from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
from typing import Iterator, Literal

from config import paths
from core.mobile_health_authority import require_health_command_authority
from core.mobile_health_contract import (
    METRICS, TERMINAL, MobileError, metrics, object_fields, text, timezone_name,
    validate_result, validate_upload,
)
from storage import mobile_health_history as history
from storage import mobile_health_reads as health_reads
from storage.lock import probe_lock_holder
from storage.mobile_store_file import store_file_admission

SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE devices (
 id TEXT PRIMARY KEY, credential_hash TEXT UNIQUE NOT NULL, installation_hash TEXT,
 instance_id TEXT NOT NULL, owner TEXT NOT NULL, name TEXT NOT NULL,
 app_version TEXT NOT NULL, metrics TEXT NOT NULL, manifest TEXT,
 created_at TEXT NOT NULL, last_seen TEXT NOT NULL, revoked_at TEXT,
 device_seq INTEGER NOT NULL DEFAULT 0, polling_until TEXT
);
CREATE TABLE pairings (
 code_hash TEXT PRIMARY KEY, request_id TEXT NOT NULL, instance_id TEXT NOT NULL,
 owner TEXT NOT NULL, expires_at TEXT NOT NULL
);
CREATE TABLE health_days (
 device_id TEXT NOT NULL REFERENCES devices(id), metric TEXT NOT NULL,
 day TEXT NOT NULL, item TEXT NOT NULL, received_at TEXT NOT NULL,
 PRIMARY KEY(device_id, metric, day)
);
CREATE TABLE metric_sync (
 device_id TEXT NOT NULL REFERENCES devices(id), metric TEXT NOT NULL,
 synced_at TEXT, last_failure TEXT, PRIMARY KEY(device_id, metric)
);
CREATE TABLE requests (
 id TEXT PRIMARY KEY, operation TEXT NOT NULL, device_id TEXT REFERENCES devices(id),
 instance_id TEXT NOT NULL, owner TEXT NOT NULL, metrics TEXT NOT NULL,
 state TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, ended_at TEXT,
 claim_token TEXT, lease_until TEXT, attempts INTEGER NOT NULL DEFAULT 0,
 result TEXT, error TEXT, late_result INTEGER NOT NULL DEFAULT 0,
 callback_session TEXT, callback_state TEXT NOT NULL DEFAULT 'pending', callback_run TEXT,
 waiter_id TEXT, waiter_until TEXT, caller TEXT NOT NULL
);
CREATE INDEX requests_device_queue ON requests(device_id, state, created_at);
CREATE INDEX requests_callback ON requests(callback_state, state);
CREATE INDEX requests_expiry ON requests(state, expires_at);
CREATE TABLE accesses (
 id INTEGER PRIMARY KEY, at TEXT NOT NULL, caller TEXT NOT NULL, session_id TEXT,
 operation TEXT NOT NULL, metrics TEXT NOT NULL, from_day TEXT, to_day TEXT
);
CREATE INDEX accesses_retention ON accesses(at);
CREATE TABLE push_attempts (
 device_key TEXT NOT NULL, at TEXT NOT NULL
);
CREATE INDEX push_budget ON push_attempts(device_key, at);
"""


def owner_unavailable(reason):
    return MobileError("instance_eligibility_unavailable", 503, details={"reason": reason})


def owner_matches(row, identity):
    row = dict(row)
    subject = identity.get("owner_subject")
    if bool(row.get("owner_subject")) != bool(subject):
        return False
    return row["instance_id"] == identity["id"] and (
        row["owner_subject"] == subject if subject else row["owner"] == identity["owner"]
    )


def same_person(row, owner, owner_subject):
    """Owner identity without the instance: a new instance id is not a new person."""
    row = dict(row)
    if owner_subject is not None:
        return row.get("owner_subject") == owner_subject
    return row.get("owner_subject") is None and row.get("owner") == owner


def _proven(proof, subject):
    return bool(proof and proof["subject"] == subject and proof["device_id"]
                and proof["linked_at"] and not proof["cleanup_pending"])


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _after(now: str, **delta) -> str:
    return (datetime.fromisoformat(now) + timedelta(**delta)).isoformat()


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def mobile_store_path() -> Path:
    return paths.get_mobile_sqlite_path()


def _require_private_source(source):
    # Applies before even the released directory/lock/file admission. A stale
    # released handle must not be able to reconnect after a cut, either.
    from core import device_channel_release
    if device_channel_release.SHIPS_V1 and source is None:
        raise MobileError('private_storage_unavailable', 503)


def open_mobile_reader(path: Path, *, timeout: float = 5, source=None) -> sqlite3.Connection:
    """Only an explicit sealed source selects that reader and its live transaction guard."""
    _require_private_source(source)
    if source is not None:
        store = source.mobile_store()
        if store.path != path:
            raise MobileError('private_storage_unavailable', 503)
        return store.open_reader(timeout)
    return sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=timeout, factory=MobileStore.connection_factory)


def mobile_job_mode(*, source=None) -> Literal["paired", "callbacks"] | None:
    """Never initialize, migrate or acquire a writer lock for a scheduling hint."""
    path = existing_mobile_store_path(source=source) if source is not None else mobile_store_path()
    if path is None:
        return None
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if path.parent.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return None
    with closing(open_mobile_reader(path, source=source)) as conn:
        if conn.execute("SELECT 1 FROM devices WHERE revoked_at IS NULL LIMIT 1").fetchone():
            return "paired"
        # Include queued connects: even if a phone never pairs, expiry owes a continuation.
        if conn.execute("SELECT 1 FROM requests WHERE callback_state IN ('pending','claimed') "
                        "AND callback_session IS NOT NULL LIMIT 1").fetchone():
            return "callbacks"
    return None


def publish_mobile_schedule_changed() -> None:
    from core.inbox_events import publish_definitions_updated

    publish_definitions_updated(definition_type="mobile-health")


def has_synced_health_data() -> bool:
    """A linked phone alone isn't synced history. Never create a store for a preview."""
    from storage.device_legacy_provider import serving_resolver, serving_layout, predecessor_health_absent
    from storage.db import get_cached_sqlite_engine

    def present(db):
        with closing(db):
            return db.execute('SELECT 1 FROM health_days LIMIT 1').fetchone() is not None

    opener = serving_resolver()
    if opener is not None:
        with get_cached_sqlite_engine().connect() as reg:
            reg.exec_driver_sql('BEGIN')
            if serving_layout(reg) == 'predecessor':
                # No serving-generation reader yet. Never under-warn about legacy history.
                return not predecessor_health_absent(reg)
            store = opener(reg).existing_store()
            return store is not None and present(store.open_reader(0))
    path = existing_mobile_store_path()
    return path is not None and present(open_mobile_reader(path, timeout=0))


def health_held() -> bool:
    """What a full revoke would clear: a linked phone or kept history. Only a
    store known to be absent or read as empty is "nothing": never under-warn."""
    from storage.device_legacy_provider import serving_resolver
    opener = serving_resolver()
    if opener is not None:
        from storage.db import get_cached_sqlite_engine
        from storage.device_cutover import CutoverNotReady
        from storage.device_legacy_provider import predecessor_health_absent, serving_layout
        with get_cached_sqlite_engine().connect() as reg:
            reg.exec_driver_sql('BEGIN')
            layout = serving_layout(reg)
            if layout == 'unavailable':
                return True  # Cannot promise that clearing this home would erase nothing.
            if layout == 'predecessor':
                return not predecessor_health_absent(reg)
            try:
                store = opener(reg).existing_store()
                if store is None:
                    return False
                with closing(store.open_reader(0)) as db:
                    return (db.execute('SELECT 1 FROM devices WHERE revoked_at IS NULL LIMIT 1').fetchone() is not None
                            or db.execute('SELECT 1 FROM health_days LIMIT 1').fetchone() is not None)
            except (CutoverNotReady, OSError, sqlite3.Error, MobileError):
                # This boolean warns about what an unbind may clear. A missing
                # or unreadable generation is not proof there is nothing held.
                return True
    try:
        os.lstat(mobile_store_path())
    except FileNotFoundError:
        return False
    except Exception:
        return True
    try:
        return MobileStore(existing_only=True).holds_health()
    except Exception:
        return True


def existing_mobile_store_path(*, source=None) -> Path | None:
    """Distinguish a legitimately absent store from lost state without creating it."""
    if source is not None:
        store = source.existing_store()
        return store.path if store is not None else None
    path = mobile_store_path()
    try:
        if not stat.S_ISDIR(path.parent.lstat().st_mode):
            raise MobileError('private_storage_unavailable', 503)
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise MobileError('private_storage_unavailable', 503) from None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise MobileError('private_storage_unavailable', 503)
    return path


def has_health_history(*, source=None) -> bool | None:
    """A missing store is empty; an unreadable store is unknown. Never initialize or migrate it."""
    try:
        path = existing_mobile_store_path(source=source)
        if path is None:
            return False
        with closing(open_mobile_reader(path, timeout=0, source=source)) as conn:
            return conn.execute('SELECT 1 FROM health_days LIMIT 1').fetchone() is not None
    except (MobileError, sqlite3.Error, OSError):
        return None


def install_mobile_schema(conn):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise MobileError("contract_unsupported", 426)
    if version == 0:
        # executescript commits implicitly; execute each schema statement
        # under the migration lock and the same explicit transaction.
        for statement in _SCHEMA.split(";"):
            if statement.strip():
                conn.execute(statement)
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    if version < 2:
        for table in ("devices", "pairings", "requests"):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN owner_subject TEXT")
        conn.execute("PRAGMA user_version=2")
    # Preserve released audit rows; schema v2 separately fences old binaries.
    if not any(col[1] == "device_id" for col in conn.execute("PRAGMA table_info(accesses)")):
        conn.execute("ALTER TABLE accesses ADD COLUMN device_id TEXT")
    # Preserve the consent extension introduced before schema v2.
    if not any(col[1] == "consent_device_id" for col in conn.execute("PRAGMA table_info(requests)")):
        conn.execute("ALTER TABLE requests ADD COLUMN consent_device_id TEXT")
    # The one owner whose health history the store holds; an owner change purges it.
    conn.execute("CREATE TABLE IF NOT EXISTS history_owner ("
                 "id INTEGER PRIMARY KEY CHECK(id=1), owner TEXT, owner_subject TEXT)")
    history.install(conn)
    # Private-store schema owns these indexes (not the shared state's Alembic schema).
    # Null-subject candidates and exact provenance must not scan historical work.
    for statement in (
        "CREATE INDEX IF NOT EXISTS devices_owner_live ON devices(owner_subject,revoked_at)",
        "CREATE INDEX IF NOT EXISTS devices_active ON devices(revoked_at,created_at DESC)",
        "CREATE INDEX IF NOT EXISTS requests_owner_state ON requests(owner_subject,state)",
        "CREATE INDEX IF NOT EXISTS requests_pending_legacy_expiry ON requests(expires_at) "
        "WHERE owner_subject IS NULL AND state IN ('queued','claimed')",
        "CREATE INDEX IF NOT EXISTS requests_device_owner ON requests(device_id,owner_subject)",
        "CREATE INDEX IF NOT EXISTS requests_consent_owner ON requests(consent_device_id,owner_subject)",
        "CREATE INDEX IF NOT EXISTS pairings_owner_expiry ON pairings(owner_subject,expires_at)",
        "CREATE INDEX IF NOT EXISTS pairings_expiry ON pairings(expires_at)",
        "CREATE INDEX IF NOT EXISTS pairings_request_owner ON pairings(request_id,owner_subject)",
    ):
        conn.execute(statement)


class MobileStore:
    connection_factory = sqlite3.Connection

    def __init__(self, path: Path | None = None, *, existing_only: bool = False):
        _require_private_source(None)
        self.path = path or mobile_store_path()
        with store_file_admission(self.path, existing_only=existing_only):
            with self.transaction() as conn:
                install_mobile_schema(conn)

    @contextmanager
    def transaction(self, *, read_only: bool = False, exclusive: bool = False, timeout: float = 5,
                    before_commit=None, after_commit=None) -> Iterator[sqlite3.Connection]:
        _require_private_source(getattr(self, 'source', None))
        conn = sqlite3.connect(self.path.absolute().as_uri() + '?mode=rw', uri=True, timeout=timeout, isolation_level=None,
                               factory=self.connection_factory)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA secure_delete=ON")
            conn.execute('BEGIN EXCLUSIVE' if exclusive else 'BEGIN' if read_only else 'BEGIN IMMEDIATE')
            yield conn
            if before_commit is not None:
                before_commit()
            try:
                conn.commit()
            except Exception:
                if after_commit is not None:
                    # The command reached COMMIT but did not get its confirmation.
                    # Rollback/close cannot prove that the first commit did not land.
                    raise MobileError('execution_unknown', 503) from None
                raise
            if after_commit is not None:
                after_commit()  # commit was confirmed; close/outer teardown is not a second commit
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def waiter_path(self, waiter_id: str) -> Path:
        if len(waiter_id) != 32 or any(char not in "0123456789abcdef" for char in waiter_id):
            raise MobileError("invalid_payload")
        return self.path.parent / "waiters" / f"{waiter_id}.lock"

    @staticmethod
    def _request(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"], "operation": row["operation"], "state": row["state"],
            "created_at": row["created_at"], "expires_at": row["expires_at"],
            "requires_user": row["operation"] == "health.connect",
            "metrics": json.loads(row["metrics"]),
            "minimum_health_version": 2 if row["consent_device_id"] else 1,
            "result": json.loads(row["result"]) if row["result"] else None,
            "error": {"code": row["error"]} if row["error"] else None,
        }

    @staticmethod
    def _audit(conn, operation, *, caller, session_id=None, names=(), start=None, end=None, device_id=None, grouping=None, at=None):
        conn.execute(
            "INSERT INTO accesses(at,caller,session_id,operation,metrics,from_day,to_day,device_id,grouping) VALUES(?,?,?,?,?,?,?,?,?)",
            (at or _now(), caller, session_id, operation, _json(list(names)), start, end, device_id, grouping),
        )

    @staticmethod
    def _expire(conn, now: str):
        conn.execute(
            "UPDATE requests SET state='expired', ended_at=? "
            "WHERE state IN ('queued','claimed') AND expires_at<=?", (now, now),
        )
        conn.execute(
            "UPDATE requests SET state='failed', error='internal', ended_at=? "
            "WHERE state='claimed' AND lease_until<=? AND attempts>=3", (now, now),
        )

    def active_device(self, conn=None) -> dict | None:
        if conn is None:
            with self.transaction() as connection:
                return self.active_device(connection)
        row = conn.execute(
            "SELECT * FROM devices WHERE revoked_at IS NULL ORDER BY created_at DESC LIMIT 1",
        ).fetchone()
        return dict(row) if row else None

    def create_request(
        self, operation: str, identity: dict, *, names=METRICS, caller="local",
        callback_session=None, waiter_id=None, wait_seconds=0,
    ) -> tuple[dict | None, bool]:
        """Select work atomically; None means confirmed scope already has upload ACKs."""
        require_health_command_authority()
        if operation == "health.refresh":
            metrics(list(names))
        if operation not in {"health.connect", "health.refresh"}:
            raise MobileError("invalid_payload")
        now = _now()
        with self.transaction() as conn:
            self._expire(conn, now)
            device = self.active_device(conn)
            if device and not owner_matches(device, identity):
                raise owner_unavailable("cloud_unavailable")
            if operation == "health.connect":
                existing = conn.execute(
                    "SELECT * FROM requests WHERE operation='health.connect' AND instance_id=? AND owner_subject IS ? AND (owner_subject IS NOT NULL OR owner=?) "
                    "AND state IN ('queued','claimed') ORDER BY created_at LIMIT 1",
                    (identity["id"], identity.get("owner_subject"), identity["owner"]),
                ).fetchone()
                if existing:
                    # Pairing/consent is not completion: retain the original
                    # continuation until upload ACK and the request result.
                    return self._request(existing), False
            confirmed = json.loads(device["metrics"]) if device else []
            expand = operation == "health.connect" and device is not None
            if operation == "health.connect":
                selected = [name for name in METRICS if name not in confirmed]
                if not selected:
                    acknowledged = {row[0] for row in conn.execute(
                        "SELECT metric FROM metric_sync WHERE device_id=? AND synced_at IS NOT NULL",
                        (device["id"],),
                    )}
                    if set(confirmed) <= acknowledged:
                        return None, False
                    # A canceled/expired setup can leave consent without data.
                    # Reuse ordinary synchronization; never reopen permission.
                    operation, expand, names = "health.refresh", False, confirmed
            if operation == "health.refresh":
                if not device:
                    raise MobileError("not_connected", 409)
                selected = confirmed
                required = set(names) & set(confirmed)
                candidates = conn.execute(
                    "SELECT * FROM requests WHERE operation='health.refresh' AND instance_id=? AND owner_subject IS ? AND (owner_subject IS NOT NULL OR owner=?) "
                    "AND device_id=? AND state IN ('queued','claimed') ORDER BY created_at",
                    (identity["id"], identity.get("owner_subject"), identity["owner"], device["id"]),
                ).fetchall()
                existing = next((row for row in candidates if required <= set(json.loads(row["metrics"]))), None)
                if existing:
                    # An immutable pre-expansion claim cannot satisfy a caller
                    # asking for newly confirmed types it never queried.
                    return self._request(existing), False
            device_id = device["id"] if operation == "health.refresh" else None
            request_id = "mreq_" + secrets.token_hex(16)
            conn.execute(
                "INSERT INTO requests(id,operation,device_id,instance_id,owner,owner_subject,metrics,state,created_at,"
                "expires_at,callback_session,callback_run,waiter_id,waiter_until,caller) "
                "VALUES(?,?,?,?,?,?,?,'queued',?,?,?,?,?,?,?)",
                (request_id, operation, device_id, identity["id"], identity["owner"], identity.get("owner_subject"), _json(selected),
                 now, _after(now, hours=24) if operation == "health.connect" else _after(now, minutes=15),
                 callback_session, secrets.token_hex(16), waiter_id,
                 _after(now, seconds=wait_seconds) if waiter_id else None, caller),
            )
            if expand:
                conn.execute("UPDATE requests SET consent_device_id=? WHERE id=?", (device["id"], request_id))
            self._audit(conn, operation, caller=caller, session_id=callback_session, names=selected)
            row = conn.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
        if callback_session and not device:
            publish_mobile_schedule_changed()
        return self._request(row), True

    def issue_pairing(self, request_id: str, identity: dict) -> dict:
        now = _now()
        with self.transaction() as conn:
            self._expire(conn, now)
            row = conn.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if row is None:
                raise MobileError("request_not_found", 404)
            if row["operation"] != "health.connect" or row["state"] in TERMINAL or row["device_id"]:
                raise MobileError("request_terminal", 410)
            if not owner_matches(row, identity):
                raise MobileError("instance_not_eligible", 403)
            code = secrets.token_urlsafe(16)
            expiry = _after(now, minutes=5)
            conn.execute(
                "INSERT INTO pairings(code_hash,request_id,instance_id,owner,expires_at,owner_subject) VALUES(?,?,?,?,?,?)",
                (_hash(code), request_id, identity["id"], identity["owner"], expiry, identity.get("owner_subject")),
            )
            return {"pairing_code": code, "expires_at": expiry,
                    "supported_metrics": list(METRICS), "metrics": json.loads(row["metrics"]),
                    "expansion": bool(row["consent_device_id"])}

    def precheck_pairing(self, payload: dict) -> None:
        """Reject unknown/expired codes locally; pair still consumes atomically."""
        code = text(payload.get("pairing_code"), limit=100)
        now = _now()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT p.code_hash FROM pairings p JOIN requests r ON r.id=p.request_id "
                "WHERE p.code_hash=? AND p.expires_at>? AND r.expires_at>? "
                "AND r.state IN ('queued','claimed') AND r.device_id IS NULL",
                (_hash(code), now, now),
            ).fetchone()
            if row is None:
                raise MobileError("device_unauthorized", 401)

    def pair(self, payload: dict, identity: dict, *, reserved_device_id: str | None = None) -> dict:
        object_fields(payload, {"pairing_code", "device_name", "platform", "app_version", "metrics"},
                      {"installation_id"})
        code = text(payload["pairing_code"], limit=100)
        name = text(payload["device_name"], limit=100)
        text(payload["app_version"], limit=80)
        if payload["platform"] != "ios":
            raise MobileError("invalid_payload")
        names = metrics(payload["metrics"])
        installation = _hash(text(payload["installation_id"], limit=100)) if "installation_id" in payload else None
        now = _now()
        with self.transaction() as conn:
            self._expire(conn, now)
            pairing = conn.execute("SELECT * FROM pairings WHERE code_hash=?", (_hash(code),)).fetchone()
            if not pairing or pairing["expires_at"] <= now:
                raise MobileError("device_unauthorized", 401)
            if not owner_matches(pairing, identity):
                raise MobileError("instance_not_eligible", 403)
            request = conn.execute("SELECT * FROM requests WHERE id=?", (pairing["request_id"],)).fetchone()
            if not request or request["state"] in TERMINAL or request["device_id"]:
                raise MobileError("request_terminal", 410)
            if request["consent_device_id"]:
                raise MobileError("contract_unsupported", 426)
            if installation:
                for old in conn.execute(
                    "SELECT id FROM devices WHERE installation_hash=? AND revoked_at IS NULL",
                    (installation,),
                ).fetchall():
                    # A replacement pairing continues the owner's history.
                    self._revoke_device(conn, old["id"], now)
            device_id = reserved_device_id or 'mdev_' + secrets.token_hex(16)
            credential = secrets.token_urlsafe(32)
            conn.execute(
                "INSERT INTO devices(id,credential_hash,installation_hash,instance_id,owner,owner_subject,name,"
                "app_version,metrics,created_at,last_seen) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (device_id, _hash(credential), installation, identity["id"], identity["owner"], identity.get("owner_subject"),
                 name, payload["app_version"], _json(names), now, now),
            )
            conn.execute("UPDATE requests SET device_id=?,metrics=? WHERE id=?",
                         (device_id, _json(names), request["id"]))
            conn.execute("DELETE FROM pairings WHERE request_id=?", (request["id"],))
            self._settle_other_connects(conn, identity, device_id, names, request["id"], now)
        publish_mobile_schedule_changed()
        return {"device_id": device_id, "credential": credential,
                "instance": {"id": identity["id"], "name": identity["name"]}}

    @staticmethod
    def _settle_other_connects(conn, identity, device_id, confirmed, winner_id, now):
        """Retire stale approval cards atomically with a confirmed-scope change.

        Covered requests finish without inventing a sync receipt. The winning
        request still follows the existing query/upload/ACK/result lifecycle.
        """
        rows = conn.execute(
            "SELECT * FROM requests WHERE operation='health.connect' AND instance_id=? AND owner_subject IS ? AND (owner_subject IS NOT NULL OR owner=?) "
            "AND id<>? AND state IN ('queued','claimed')",
            (identity["id"], identity.get("owner_subject"), identity["owner"], winner_id),
        ).fetchall()
        for row in rows:
            covered = (row["consent_device_id"] in (None, device_id)
                       and row["device_id"] in (None, device_id)
                       and set(json.loads(row["metrics"])) <= set(confirmed))
            conn.execute("UPDATE requests SET state=?,ended_at=?,result=NULL,error=NULL WHERE id=?",
                         ("succeeded" if covered else "canceled", now, row["id"]))
            conn.execute("DELETE FROM pairings WHERE request_id=?", (row["id"],))

    @staticmethod
    def _revoke_device(conn, device_id: str, now: str, *, purge: bool = False):
        """End one device's link. Health history belongs to the owner, not the
        phone: it is purged only for an owner change or an explicit clear."""
        conn.execute("UPDATE devices SET revoked_at=?,polling_until=NULL WHERE id=?", (now, device_id))
        if purge:
            conn.execute("DELETE FROM health_days WHERE device_id=?", (device_id,))
        conn.execute("DELETE FROM metric_sync WHERE device_id=?", (device_id,))
        conn.execute(
            "UPDATE requests SET state='canceled',ended_at=? WHERE (device_id=? OR consent_device_id=?) "
            "AND state IN ('queued','claimed')", (now, device_id, device_id),
        )

    def authenticate(self, credential: str, identity: dict) -> dict:
        now = _now()
        # Commit expiry / purge before returning the refusal.
        refusal = None
        device = None
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM devices WHERE credential_hash=?", (_hash(credential),)).fetchone()
            if row is None:
                refusal = MobileError("device_unauthorized", 401)
            elif row["revoked_at"]:
                refusal = MobileError("device_revoked", 403)
            elif bool(row["owner_subject"]) != bool(identity.get("owner_subject")):
                raise owner_unavailable("legacy_owner_unproven" if identity.get("owner_subject") else "cloud_owner_subject_unsupported")
            elif row["last_seen"] <= _after(now, days=-60):
                self._revoke_device(conn, row["id"], now)
                refusal = MobileError("device_revoked", 403)
            elif not owner_matches(row, identity):
                self._revoke_device(conn, row["id"], now,
                                    purge=not same_person(row, identity["owner"], identity.get("owner_subject")))
                refusal = MobileError("instance_not_eligible", 403)
            else:
                conn.execute("UPDATE devices SET last_seen=? WHERE id=?", (now, row["id"]))
                device = dict(row)
        if refusal:
            if row is not None and not row["revoked_at"]:
                publish_mobile_schedule_changed()
            raise refusal
        return device

    def lookup_credential(self, credential: str) -> dict:
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM devices WHERE credential_hash=?", (_hash(credential),)).fetchone()
            if row is None:
                raise MobileError("device_unauthorized", 401)
            if row["revoked_at"]:
                raise MobileError("device_revoked", 403)
            return dict(row)

    def manifest(self, device: dict, payload: dict) -> dict:
        object_fields(payload, {"contract", "app_version", "os_version", "timezone", "metrics",
                                "background_delivery", "push_wake"}, {"pairing_code", "request_id"})
        if type(payload["contract"]) is not int or payload["contract"] != 1:
            raise MobileError("contract_unsupported", 426)
        text(payload["app_version"], limit=80)
        text(payload["os_version"], limit=80)
        timezone_name(payload["timezone"])
        names = metrics(payload["metrics"])
        if type(payload["background_delivery"]) is not bool or type(payload["push_wake"]) is not bool:
            raise MobileError("invalid_payload")
        now = _now()
        consent_changed = False
        with self.transaction() as conn:
            self._ensure_active(conn, device["id"])
            self._expire(conn, now)
            current = conn.execute("SELECT * FROM devices WHERE id=?", (device["id"],)).fetchone()
            confirmed = json.loads(current["metrics"])
            if "pairing_code" in payload or "request_id" in payload:
                code = text(payload.get("pairing_code"), limit=100)
                request_id = text(payload.get("request_id"), limit=100)
                row = conn.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
                if (not row or row["consent_device_id"] != device["id"]
                        or not owner_matches(row, {**device, "id": device["instance_id"]})):
                    raise MobileError("request_not_found", 404)
                if row["device_id"] is None:
                    pairing = conn.execute("SELECT * FROM pairings WHERE code_hash=? AND request_id=?",
                                           (_hash(code), request_id)).fetchone()
                    if row["state"] in TERMINAL:
                        raise MobileError("request_terminal", 410)
                    if not pairing or pairing["expires_at"] <= now:
                        raise MobileError("request_terminal", 410)
                    additions = json.loads(row["metrics"])
                    if set(names) != set(confirmed) | set(additions):
                        raise MobileError("unsupported_metric")
                    confirmed = [name for name in METRICS if name in names]
                    conn.execute("UPDATE devices SET metrics=? WHERE id=?", (_json(confirmed), device["id"]))
                    conn.execute("UPDATE requests SET device_id=? WHERE id=?", (device["id"], request_id))
                    conn.execute("DELETE FROM pairings WHERE request_id=?", (request_id,))
                    self._settle_other_connects(conn, {"id": device["instance_id"], "owner": device["owner"], "owner_subject": device.get("owner_subject")},
                                                device["id"], confirmed, request_id, now)
                    consent_changed = True
                # Bound requests already consumed consent; retries do not expand it further.
            if not set(names) <= set(confirmed):
                raise MobileError("unsupported_metric")
            stored_manifest = {key: value for key, value in payload.items()
                               if key not in {"pairing_code", "request_id"}}
            conn.execute("UPDATE devices SET manifest=?,app_version=? WHERE id=?",
                         (_json(stored_manifest), payload["app_version"], device["id"]))
            cursor, seq = history.progress(conn, device["id"])
        if consent_changed:
            publish_mobile_schedule_changed()
        return {"accepted_at": now, "supported_metrics": list(METRICS), "confirmed_metrics": confirmed,
                "health_history": {"version": 1, "accepted_seq": seq, **(cursor or {"from": None, "complete": False})}}

    @staticmethod
    def _ensure_active(conn, device_id):
        row = conn.execute("SELECT revoked_at FROM devices WHERE id=?", (device_id,)).fetchone()
        if row is None or row["revoked_at"]:
            raise MobileError("device_revoked", 403)

    def upload(self, device: dict, payload: dict, *, _writer=None) -> dict:
        confirmed = json.loads(device["metrics"])
        validate_upload(payload, allowed_metrics=confirmed)
        now = _now()
        # Channel callers own the writer through both the day write and its ACK evidence.
        with (self.transaction() if _writer is None else nullcontext(_writer)) as conn:
            self._ensure_active(conn, device["id"])
            current = conn.execute("SELECT device_seq,metrics FROM devices WHERE id=?", (device["id"],)).fetchone()
            scope = set(json.loads(current["metrics"]))
            if payload.get("stream") == "history":
                if set(confirmed) != scope:  # consent may have expanded since authentication
                    raise MobileError("unsupported_metric")
                return history.accept(conn, device["id"], payload, now)
            if payload["device_seq"] <= current["device_seq"]:
                raise MobileError("stale_seq", 409)
            for item in payload["items"]:
                # An entirely empty day never replaces a stored day with data: a withdrawn
                # iOS read permission reads as empty and must not blank history.
                conn.execute(
                    "INSERT INTO health_days VALUES(?,?,?,?,?) ON CONFLICT(device_id,metric,day) "
                    "DO UPDATE SET item=excluded.item,received_at=excluded.received_at "
                    "WHERE json_extract(excluded.item,'$.availability')!='empty' "
                    "OR json_extract(health_days.item,'$.availability')='empty'",
                    (device["id"], item["metric"], item["day"], _json(item), now),
                )
            for name in payload["window"]["metrics"]:
                failure = next((value for value in payload["failures"] if value["metric"] == name), None)
                if failure:
                    conn.execute(
                        "INSERT INTO metric_sync(device_id,metric,last_failure) VALUES(?,?,?) "
                        "ON CONFLICT(device_id,metric) DO UPDATE SET last_failure=excluded.last_failure",
                        (device["id"], name, _json({"at": failure["at"], "code": failure["code"]})),
                    )
                else:
                    conn.execute(
                        "INSERT INTO metric_sync VALUES(?,?,?,NULL) ON CONFLICT(device_id,metric) "
                        "DO UPDATE SET synced_at=excluded.synced_at,last_failure=NULL",
                        (device["id"], name, now),
                    )
            if (payload.get("stream") == "recent" and not payload["failures"]
                    and set(payload["window"]["metrics"]) == scope):
                conn.execute("INSERT INTO health_history(device_id,from_day) VALUES(?,?) "
                             "ON CONFLICT(device_id) DO NOTHING", (device["id"], payload["window"]["from"]))
            conn.execute("UPDATE devices SET device_seq=? WHERE id=?", (payload["device_seq"], device["id"]))
        return {"accepted_seq": payload["device_seq"], "received_at": now}

    def set_polling(self, device_id: str, seconds: int) -> None:
        with self.transaction() as conn:
            self._ensure_active(conn, device_id)
            conn.execute("UPDATE devices SET polling_until=? WHERE id=?",
                         (_after(_now(), seconds=seconds) if seconds else None, device_id))

    def clear_polling(self, device_id: str) -> None:
        with self.transaction() as conn:
            conn.execute("UPDATE devices SET polling_until=NULL WHERE id=?", (device_id,))

    def claim(self, device_id: str, *, maximum: int, request_id: str | None = None) -> dict:
        now = _now()
        with self.transaction() as conn:
            self._ensure_active(conn, device_id)
            self._expire(conn, now)
            rows = conn.execute(
                "SELECT * FROM requests WHERE device_id=? AND (? IS NULL OR id=?) "
                "AND (state='queued' OR (state='claimed' AND lease_until<=? AND attempts<3)) "
                "ORDER BY created_at LIMIT ?",
                (device_id, request_id, request_id, now, maximum),
            ).fetchall()
            result = []
            for row in rows:
                token = secrets.token_urlsafe(32)
                conn.execute(
                    "UPDATE requests SET state='claimed',claim_token=?,lease_until=?,attempts=attempts+1 WHERE id=?",
                    (token, _after(now, seconds=60), row["id"]),
                )
                claimed = self._request(row)
                claimed.pop("result")
                claimed.pop("error")
                claimed["state"], claimed["claim_token"] = "claimed", token
                result.append(claimed)
            return {"requests": result}

    def result(self, device: dict, request_id: str, payload: dict) -> dict:
        outcome = self._record_result(device, request_id, payload)
        if outcome.pop("recorded", False):
            publish_mobile_schedule_changed()  # A terminal may owe a continuation: deliver now.
        return outcome

    def _record_result(self, device: dict, request_id: str, payload: dict) -> dict:
        now = _now()
        with self.transaction() as conn:
            self._ensure_active(conn, device["id"])
            self._expire(conn, now)
            row = conn.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if row is None or row["device_id"] != device["id"]:
                raise MobileError("request_not_found", 404)
            validate_result(payload, json.loads(row["metrics"]))
            if not row["claim_token"] or not secrets.compare_digest(row["claim_token"], payload["claim_token"]):
                raise MobileError("claim_mismatch", 409)
            if row["state"] == "canceled":
                conn.execute("UPDATE requests SET late_result=late_result+1 WHERE id=?", (request_id,))
                return {"state": "canceled"}
            if row["state"] in {"succeeded", "failed"}:
                return {"state": row["state"]}
            if row["state"] in TERMINAL:
                raise MobileError("request_terminal", 410)
            if row["lease_until"] <= now:
                raise MobileError("claim_mismatch", 409)
            if payload["outcome"] == "succeeded":
                # A receipt cannot assert completion without the preceding upload.
                synced = {
                    value["metric"] for value in conn.execute(
                        "SELECT metric FROM metric_sync WHERE device_id=? AND synced_at>=?",
                        (device["id"], row["created_at"]),
                    )
                }
                if not set(json.loads(row["metrics"])) <= synced:
                    raise MobileError("incomplete_window")
            conn.execute(
                "UPDATE requests SET state=?,result=?,error=?,ended_at=? WHERE id=?",
                (payload["outcome"], _json(payload["result"]) if "result" in payload else None,
                 payload.get("error", {}).get("code"), now, request_id),
            )
            return {"state": payload["outcome"], "recorded": True}

    def show_request(self, request_id: str) -> dict:
        require_health_command_authority()
        with self.transaction() as conn:
            self._expire(conn, _now())
            row = conn.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if row is None:
                raise MobileError("request_not_found", 404)
            return self._request(row)

    def request_for_identity(self, request_id: str, identity: dict) -> dict:
        with self.transaction() as conn:
            self._expire(conn, _now())
            row = conn.execute(
                "SELECT * FROM requests WHERE id=? AND instance_id=? AND owner_subject IS ? AND (owner_subject IS NOT NULL OR owner=?)",
                (request_id, identity["id"], identity.get("owner_subject"), identity["owner"]),
            ).fetchone()
            if row is None:
                raise MobileError("request_not_found", 404)
            return self._request(row)

    def cancel_request(self, request_id: str, *, consume_callback: bool = False) -> None:
        with self.transaction() as conn:
            canceled = conn.execute(
                "UPDATE requests SET state='canceled',ended_at=? WHERE id=? AND state IN ('queued','claimed')",
                (_now(), request_id),
            ).rowcount
            if consume_callback:
                conn.execute(
                    "UPDATE requests SET callback_state='consumed',waiter_id=NULL,waiter_until=NULL "
                    "WHERE id=? AND state='canceled' AND callback_state='pending'",
                    (request_id,),
                )
            conn.execute("DELETE FROM pairings WHERE request_id=?", (request_id,))
        if canceled and not consume_callback:
            publish_mobile_schedule_changed()

    def finish_wait(self, request_id: str, waiter_id: str, *, consumed: bool) -> bool:
        with self.transaction() as conn:
            updated = conn.execute(
                "UPDATE requests SET callback_state=?,waiter_id=NULL,waiter_until=NULL "
                "WHERE id=? AND waiter_id=? AND callback_state='pending'",
                ("consumed" if consumed else "pending", request_id, waiter_id),
            ).rowcount == 1
        if updated and not consumed:
            publish_mobile_schedule_changed()  # The released continuation may already be owed.
        return updated

    def arm_wait(self, request_id: str, waiter_id: str, seconds: float) -> bool:
        require_health_command_authority()
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if row is None:
                raise MobileError("request_not_found", 404)
            if row["callback_state"] != "pending":
                return False
            now = _now()
            if row["waiter_id"]:
                # A bounded reservation and an OS lock jointly establish
                # ownership. An expired deadline alone cannot evict a live
                # waiter; an unexpired reservation cannot be reclaimed either.
                if not row["waiter_until"] or row["waiter_until"] > now:
                    return False
                if probe_lock_holder(self.waiter_path(row["waiter_id"])) != "free":
                    return False
            # BEGIN IMMEDIATE serializes reclaimers with callbacks and
            # finish_wait; the old ID can no longer consume this continuation.
            conn.execute("UPDATE requests SET waiter_id=?,waiter_until=? WHERE id=?",
                         (waiter_id, _after(now, seconds=seconds), request_id))
            return True

    def pending_callbacks(self) -> list[dict]:
        now = _now()
        result = []
        with self.transaction() as conn:
            self._expire(conn, now)
            rows = conn.execute(
                "SELECT * FROM requests WHERE callback_state IN ('pending','claimed') "
                "AND state IN ('succeeded','failed','expired','canceled') AND callback_session IS NOT NULL LIMIT 100",
            ).fetchall()
            for row in rows:
                if row["waiter_id"] and row["waiter_until"] > now:
                    # A missing file cannot prove death before the declared bound.
                    if probe_lock_holder(self.waiter_path(row["waiter_id"])) != "free":
                        continue
                if row["callback_state"] == "pending":
                    conn.execute("UPDATE requests SET callback_state='claimed',waiter_id=NULL WHERE id=?",
                                 (row["id"],))
                result.append({**self._request(row), "callback_session": row["callback_session"],
                               "callback_run": row["callback_run"]})
        return result

    def callback_sent(self, request_id: str) -> None:
        with self.transaction() as conn:
            conn.execute("UPDATE requests SET callback_state='sent' WHERE id=? AND callback_state='claimed'",
                         (request_id,))

    def take_push_budget(self, device_key: str) -> bool:
        now = _now()
        with self.transaction() as conn:
            conn.execute("DELETE FROM push_attempts WHERE at<=?", (_after(now, hours=-1),))
            count = conn.execute("SELECT count(*) FROM push_attempts WHERE device_key=?", (device_key,)).fetchone()[0]
            if count >= 3:
                return False
            conn.execute("INSERT INTO push_attempts VALUES(?,?)", (device_key, now))
            return True

    def has_subject(self, conn=None) -> bool:
        if conn is None:
            with self.transaction() as connection:
                return self.has_subject(connection)
        return any(conn.execute(f"SELECT 1 FROM {table} WHERE owner_subject IS NOT NULL LIMIT 1").fetchone()
                   for table in ("devices", "pairings", "requests", "history_owner"))

    @staticmethod
    def _migrate_owner(conn, identity, proof_for, now):
        """Only exact registry links can promote legacy provenance to an identity."""
        subject = identity["owner_subject"]
        instance = identity["id"]

        def proven(column, value):
            return _proven(proof_for(column, value) if proof_for else None, subject)

        proven_devices = set()
        for row in conn.execute("SELECT * FROM devices WHERE owner_subject IS NULL AND revoked_at IS NULL"):
            if row["instance_id"] == instance and proven("mobile_id", row["id"]):
                proven_devices.add(row["id"])
            else:
                raise owner_unavailable("legacy_owner_unproven")
        candidates = {row["id"]: row for row in conn.execute(
            "SELECT * FROM requests WHERE owner_subject IS NULL AND state IN ('queued','claimed')")}
        # A device's related history is promoted once, by indexed exact device keys.
        # Unrelated terminal history and revoked devices never become recurring work.
        for device_id in proven_devices:
            for column in ("device_id", "consent_device_id"):
                for row in conn.execute(f"SELECT * FROM requests WHERE {column}=? AND owner_subject IS NULL",
                                        (device_id,)):
                    candidates[row["id"]] = row
        live_pairings = conn.execute(
            "SELECT * FROM pairings WHERE owner_subject IS NULL AND expires_at>?", (now,)).fetchall()
        for pairing in live_pairings:
            row = conn.execute("SELECT * FROM requests WHERE id=? AND owner_subject IS NULL",
                               (pairing["request_id"],)).fetchone()
            if row:
                candidates[row["id"]] = row
        proven_requests = set()
        for row in candidates.values():
            if row["instance_id"] == instance and (
                row["device_id"] in proven_devices or row["consent_device_id"] in proven_devices
                or any(proven("code_hash", code[0]) for code in conn.execute(
                    "SELECT code_hash FROM pairings WHERE request_id=?", (row["id"],)))
            ):
                proven_requests.add(row["id"])
            elif row["state"] not in TERMINAL:
                raise owner_unavailable("legacy_owner_unproven")
        for row in live_pairings:
            if row["request_id"] not in proven_requests:
                raise owner_unavailable("legacy_owner_unproven")
        conn.executemany("UPDATE devices SET owner_subject=? WHERE id=?", [(subject, key) for key in proven_devices])
        conn.executemany("UPDATE requests SET owner_subject=? WHERE id=?", [(subject, key) for key in proven_requests])
        conn.executemany("UPDATE pairings SET owner_subject=? WHERE request_id=? AND instance_id=?",
                         [(subject, key, instance) for key in proven_requests])

    def retire_other_identities(self, *, instance: str, owner: str, expected_device: str | None,
                                owner_subject=None, proof_for=None, retire=True) -> None:
        """Migrate before comparing, under registry-before-private-store lock order."""
        now = _now()
        with self.transaction() as conn:
            current = self.active_device(conn)
            if (current['id'] if current else None) != expected_device:
                raise owner_unavailable("cloud_unavailable")
            if owner_subject is None and self.has_subject(conn):
                raise owner_unavailable("cloud_owner_subject_unsupported")
            self._expire(conn, now)
            if owner_subject is not None:
                self._migrate_owner(conn, {"id": instance, "owner_subject": owner_subject}, proof_for, now)
                other = '(owner_subject IS NOT NULL AND (instance_id != ? OR owner_subject != ?))'
                args = (instance, owner_subject)
            else:
                other = '(instance_id != ? OR owner != ?)'
                args = (instance, owner)
            if not retire:
                return
            devices = conn.execute(f'SELECT * FROM devices WHERE revoked_at IS NULL AND {other}', args).fetchall()
            for row in devices:
                # A new instance id for the same person ends the link but keeps history.
                self._revoke_device(conn, row['id'], now, purge=not same_person(row, owner, owner_subject))
            history = self._settle_history_owner(conn, instance, owner, owner_subject, proof_for)
            # Expired codes grant no authority and remain ordinary cleanup work.
            codes = conn.execute(f'DELETE FROM pairings WHERE expires_at>? AND {other}', (now, *args)).rowcount
            requests = conn.execute(f"UPDATE requests SET state='canceled',ended_at=? WHERE state IN ('queued','claimed')"
                                    f' AND {other}', (now, *args)).rowcount
            if not (devices or codes or requests or history):
                return
            self._audit(conn, 'health.revoke', caller='instance-policy')
        publish_mobile_schedule_changed()

    @staticmethod
    def _settle_history_owner(conn, instance, owner, owner_subject, proof_for) -> int:
        """History kept from ended links never passes to another owner.

        O(1) while the owner is unchanged; on a change, ended devices of anyone
        else lose their days once. Under a subject, an ended legacy device keeps
        its days only with exact registry proof; unproven provenance is another owner.
        """
        held = conn.execute("SELECT owner, owner_subject FROM history_owner WHERE id=1").fetchone()
        if held and same_person(held, owner, owner_subject):
            return 0
        purged = 0
        for row in conn.execute("SELECT * FROM devices WHERE revoked_at IS NOT NULL").fetchall():
            if same_person(row, owner, owner_subject):
                continue
            if (owner_subject is not None and row["owner_subject"] is None and row["instance_id"] == instance
                    and proof_for and _proven(proof_for("mobile_id", row["id"]), owner_subject)):
                conn.execute("UPDATE devices SET owner_subject=? WHERE id=?", (owner_subject, row["id"]))
                continue
            purged += conn.execute("DELETE FROM health_days WHERE device_id=?", (row["id"],)).rowcount
        conn.execute("INSERT INTO history_owner(id,owner,owner_subject) VALUES(1,?,?) ON CONFLICT(id) DO UPDATE "
                     "SET owner=excluded.owner,owner_subject=excluded.owner_subject", (owner, owner_subject))
        return purged

    def holds_health(self) -> bool:
        """A linked phone or kept history: what a full revoke would clear."""
        with self.transaction() as conn:
            return (self.active_device(conn) is not None
                    or conn.execute("SELECT 1 FROM health_days LIMIT 1").fetchone() is not None)

    def revoke_confirmed_pairing(self, device_id: str, *, instance: str, owner: str, owner_subject=None,
                                 legacy_subject_proven=False) -> None:
        """Recheck the exact private enrollment in the same transaction that ends it."""
        with self.transaction() as conn:
            row = conn.execute('SELECT * FROM devices WHERE id=? AND revoked_at IS NULL', (device_id,)).fetchone()
            if row is None:
                return
            # The deferred worker holds the registry lock and proved this exact
            # legacy enrollment against the live subject, including its link timestamp.
            legacy_match = (legacy_subject_proven and owner_subject is not None
                            and row["owner_subject"] is None and row["instance_id"] == instance)
            if not legacy_match and not owner_matches(row, {"id": instance, "owner": owner, "owner_subject": owner_subject}):
                return
            if legacy_match:
                # The proof makes this history the subject's: keep it through the next owner check.
                conn.execute("UPDATE devices SET owner_subject=? WHERE id=?", (owner_subject, device_id))
            self._revoke_device(conn, device_id, _now())
            self._audit(conn, 'health.revoke', caller='device_sign_out')
        publish_mobile_schedule_changed()

    def revoke(self, *, device_id: str | None = None, caller="local", session_id=None, notify=True) -> dict:
        """Without device_id: disconnect and clear (every device, all history).
        With device_id: end that device's link; the owner's history stays."""
        require_health_command_authority()
        with self.transaction() as conn:
            self.revoke_locked(conn, device_id=device_id, caller=caller, session_id=session_id)
        if notify:
            publish_mobile_schedule_changed()
        return {"purged": device_id is None}

    def revoke_locked(self, conn, *, device_id=None, caller, session_id=None, erase_at=None):
        """Apply a previously authorized retirement inside the caller's private writer."""
        now = _now()
        ids = ([device_id] if device_id else [r[0] for r in conn.execute('SELECT id FROM devices WHERE revoked_at IS NULL')])
        for identifier in ids:
            self._revoke_device(conn, identifier, now)
        if device_id is None:
            conn.execute('DELETE FROM health_days')
            conn.execute('DELETE FROM metric_sync')
            conn.execute("UPDATE requests SET state='canceled',ended_at=? WHERE state IN ('queued','claimed')", (now,))
            conn.execute('DELETE FROM pairings')
        # The registry can lose the acknowledgement of a committed root erase.
        # Retry its mutations under the root fence, not its audit entry.
        if erase_at is None or not conn.execute(
            "SELECT 1 FROM accesses WHERE at=? AND operation='health.revoke' AND caller=? AND session_id IS ?",
            (erase_at, caller, session_id),
        ).fetchone():
            self._audit(conn, 'health.revoke', caller=caller, session_id=session_id, at=erase_at)

    def cleanup(self) -> None:
        # Health days have no age limit. An unused credential is revoked, but its
        # history stays; only revoke() without a device or an owner change clears it.
        now = _now()
        with self.transaction() as conn:
            self._expire(conn, now)
            expired = conn.execute("SELECT id FROM devices WHERE revoked_at IS NULL AND last_seen<=?",
                                   (_after(now, days=-60),)).fetchall()
            for row in expired:
                self._revoke_device(conn, row["id"], now)
            conn.execute("DELETE FROM pairings WHERE expires_at<=?", (now,))
            conn.execute("DELETE FROM pairings WHERE request_id IN "
                         "(SELECT id FROM requests WHERE ended_at<=?)", (_after(now, days=-7),))
            conn.execute("DELETE FROM requests WHERE ended_at<=?", (_after(now, days=-7),))
            conn.execute("DELETE FROM accesses WHERE at<=?", (_after(now, days=-90),))
            conn.execute("DELETE FROM push_attempts WHERE at<=?", (_after(now, hours=-1),))
        if expired:
            publish_mobile_schedule_changed()

    @staticmethod
    def read_enrollment(conn):
        row = conn.execute('SELECT id,instance_id,owner_subject,last_seen,metrics FROM devices WHERE revoked_at IS NULL '
                           'ORDER BY created_at DESC LIMIT 1').fetchone()
        if row and row[3] > _after(_now(), days=-60):
            return dict(id=row[0], instance_id=row[1], owner_subject=row[2], grant=_hash(row[4]))
        return None

    @staticmethod
    def read_owner_settled(conn, subject):
        now = _now()
        return (conn.execute('SELECT 1 FROM history_owner WHERE id=1 AND owner_subject=?', (subject,)).fetchone()
                and not conn.execute('SELECT 1 FROM devices WHERE owner_subject IS NULL AND revoked_at IS NULL '
                                     'UNION ALL SELECT 1 FROM requests WHERE owner_subject IS NULL '
                                     "AND state IN ('queued','claimed') AND expires_at>? "
                                     'UNION ALL SELECT 1 FROM pairings WHERE owner_subject IS NULL AND expires_at>? '
                                     'LIMIT 1', (now, now)).fetchone())

    def status(self, *, proof=None) -> dict:
        require_health_command_authority()
        self.cleanup()
        return self._status_selected(proof, self.active_device)

    def _status_selected(self, proof, select_device):
        for _ in self._attempts(proof is not None, proof):
            with (self.transaction(read_only=True) if proof else self.transaction()) as conn:
                version = self._snapshot_version(conn) if proof else None
                device = select_device(conn)
                if proof:
                    proof.check_producer(conn, device)
                if device is None:
                    return {"connected": False, "metrics": {}}
                result = self._status_snapshot(conn, device)
                if proof:
                    conn.commit()
                    if not self._release_snapshot(conn, version, proof):
                        continue
                return result
        raise MobileError("health_read_changed", 409)

    @staticmethod
    def _status_snapshot(conn, device):
        manifest = health_reads.device_manifest(device)
        cursor, _ = history.progress(conn, device["id"])
        return {
            **({"history": cursor} if cursor else {}),
            "connected": True,
            "confirmed_metrics": json.loads(device["metrics"]),
            "device": {"id": device["id"], "name": device["name"], "app_version": device["app_version"],
                       "last_contact_at": device["last_seen"]},
            "metrics": {
                row["metric"]: {"synced_at": row["synced_at"],
                                "last_failure": json.loads(row["last_failure"]) if row["last_failure"] else None}
                for row in conn.execute("SELECT * FROM metric_sync WHERE device_id=?", (device["id"],))
            },
            "background_delivery": manifest.get("background_delivery", False),
            "live": bool(device["polling_until"] and device["polling_until"] > _now()),
        }

    @staticmethod
    def _attempts(optimistic, proof):
        for attempt in range(3 if optimistic else 1):
            if attempt and proof:
                # Original preflight ran before private open. Repeat it outside
                # *all* private transactions, against that same proof attempt.
                proof.check_external()
            yield attempt

    @staticmethod
    def _snapshot_version(conn):
        return conn.execute('PRAGMA data_version').fetchone()[0]

    @classmethod
    def _release_snapshot(cls, conn, version, proof):
        # External admission pins its read snapshot with no private transaction.
        if proof:
            proof.check_external()
        conn.execute('BEGIN IMMEDIATE')
        unchanged = cls._snapshot_version(conn) == version
        if proof:
            proof.check_release(conn)  # Authority or age change is a miss, never a retry.
        return unchanged

    def calendar_today(self) -> date:
        """Relative CLI windows use the phone's local daily calendar."""
        require_health_command_authority()
        with self.transaction() as conn:
            return self._calendar_today(conn)

    def _calendar_today(self, conn) -> date:
        return self._device_today(conn, self.active_device(conn))

    @staticmethod
    def _device_today(conn, device) -> date:
        from zoneinfo import ZoneInfo
        zone = health_reads.device_manifest(device).get('timezone')
        if zone is None and device:
            row = conn.execute(
                "SELECT item FROM health_days WHERE device_id=? ORDER BY received_at DESC LIMIT 1",
                (device["id"],),
            ).fetchone()
            zone = json.loads(row["item"])["timezone"] if row else None
        now = datetime.fromisoformat(_now())
        return now.astimezone(ZoneInfo(zone) if zone else None).date()

    def read(self, names: list[str], start: str | None, end: str | None, *, caller: str, session_id=None,
             max_age: float | None = None, by: str | None = None, proof=None, window=None) -> dict:
        return self._read_selected(names, start, end, caller=caller, session_id=session_id, max_age=max_age,
                                   by=by, proof=proof, window=window, selection=None)

    def _read_selected(self, names, start, end, *, caller, session_id, max_age, by, proof, window, selection):
        from core.mobile_health_contract import day
        require_health_command_authority()
        metrics(names)
        # A cached read stages its calendar here; a live read keeps the shipped
        # short atomic path and long/grouped three-attempt retry unchanged.
        optimistic = proof is not None
        if not optimistic:
            first, last = day(start), day(end)
            selected = health_reads.grouping(by, (last - first).days + 1)
            optimistic = selected != 'day' or (last - first).days >= 30
        if selection is None:
            self.cleanup()
            select_device, snapshot_metric = self.active_device, health_reads.snapshot_metric
        else:
            select_device, snapshot_metric = selection.device, selection.snapshot
            if selection.grant and selection.grant.account != selection.grant.owner:
                # Recheck the person's registry fence before the final read
                # audit, even when reducing a single day.
                optimistic = True
        # Recompute all read inputs across retries; never carry forward a winner or cursor.
        enrollment = None
        for _ in self._attempts(optimistic, proof):
            with self.transaction(read_only=optimistic) as conn:
                # Both fences on the same connection: data_version is connection-local.
                version = self._snapshot_version(conn) if optimistic else None
                device = select_device(conn)
                if proof:
                    proof.check_producer(conn, device)
                    if window is not None:
                        zone = getattr(proof, 'source_zone', None)
                        if zone:
                            from zoneinfo import ZoneInfo
                            today = datetime.fromisoformat(_now()).astimezone(ZoneInfo(zone)).date()
                        else:
                            today = self._calendar_today(conn) if selection is None else self._device_today(conn, device)
                        start, end = window(today)
                    first, last = day(start), day(end)
                    selected = health_reads.grouping(by, (last - first).days + 1)
                if not device:
                    raise MobileError("not_connected", 409)
                key = (device['id'], device['instance_id'])
                if selection is None:
                    key += (device['owner_subject'], device['owner'] if device['owner_subject'] is None else None)
                if enrollment is not None and key != enrollment:
                    raise MobileError("not_connected", 409)
                enrollment = key
                if selection is None and device["owner_subject"] is None and self.has_subject(conn):
                    raise owner_unavailable("cloud_owner_subject_unsupported")
                cursor, _ = history.progress(conn, device["id"])
                snapshot = {name: snapshot_metric(conn, device, name, start, end, cursor) for name in names}
                if optimistic:
                    conn.commit()  # No private-store lock while reducing a long range.
                now = datetime.fromisoformat(_now())
                result = {name: health_reads.read_metric(snapshot.pop(name), device, name, first, last, selected, cursor, max_age, now)
                          for name in names}
                if optimistic and not self._release_snapshot(conn, version, proof):
                    active = select_device(conn)
                    if not active or active["id"] != device["id"]:
                        raise MobileError("not_connected", 409)
                    del result
                    continue
                self._audit(conn, "health.read", caller=caller, session_id=session_id, names=names,
                            start=start, end=end, device_id=device["id"], grouping=selected)
                return {**({"by": selected} if by is not None or selected != "day" else {}),
                        **({"history": cursor} if cursor else {}), "metrics": result}
        raise MobileError("health_read_changed", 409)
