"""Quiet, instance-local observations, never a source of session authority.

The migration's table and nullable link deliberately aren't in the mandatory
application schema (including SELECT remote_device_sessions.* via the model).
Even a broken or missing table must not prevent startup, login or sign-out.
"""
from __future__ import annotations

import hmac
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing

from sqlalchemy import column, literal_column, table

from config import paths
from storage import remote_access_authorization_service as auth
from storage.db import try_admitted_sqlite_writer
from storage.optional_step import StepFailed, optional_step
from vibe.authorization import normalize_instance_role
from vibe.device_metadata import binding_key, describe

COOKIE = "__Host-avibe_device_proof"
DAY = 86400
LIFETIME = 400 * DAY
_LIMIT = 100
_PREFIX = "remote_access.device_proof.v1."


def _meta(conn, key):
    raw = conn.exec_driver_sql("SELECT value_json FROM state_meta WHERE key=?", (_PREFIX + key,)).scalar()
    return json.loads(raw) if raw is not None else None


def _save(conn, key, value, now):
    conn.exec_driver_sql(
        "INSERT INTO state_meta(key,value_json,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
        (_PREFIX + key, json.dumps(value, separators=(",", ":")), str(now)),
    )


def _count(conn, now, kind, reason):
    # One UTC day per slot. No input strings, identifiers or proof material.
    day = now // DAY
    key = f"counts.{day % 90}"
    slot = _meta(conn, key)
    if not slot or slot["day"] != day:
        slot = {"day": day, "counts": {}}
    counts = slot["counts"].setdefault(kind, {})
    counts[reason] = counts.get(reason, 0) + 1
    _save(conn, key, slot, now)


def _end_binding(conn, binding, now):
    conn.exec_driver_sql("UPDATE remote_device_proofs SET revoked_at=? WHERE revoked_at IS NULL AND binding=?",
                         (now, binding))


def _owner_sign_in(conn, binding, subject, now, callback):
    # A pre-upgrade page may seed the owner, but only a fresh sign-in can
    # change it. An older browser's next visit cannot undo the change.
    previous = _meta(conn, "owner")
    if previous and previous[0] == binding:
        if not callback or previous[1] == subject:
            return
        _end_binding(conn, binding, now)
    _save(conn, "owner", [binding, subject], now)


def _digest(secret, value):
    return hmac.digest(secret.encode(), b"device-proof:v1:" + value.encode("ascii"), "sha256").hex()


def _check(conn, secret, value, binding, generation, subject, role, now):
    if value is None:
        return None, "none"
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
        return None, "unknown"
    row = conn.exec_driver_sql(
        "SELECT id,binding,generation,subject,confirmed_role,last_used_at,renewed_at,revoked_at "
        "FROM remote_device_proofs WHERE digest=?", (_digest(secret, value),),
    ).first()
    if not row:
        return None, "unknown"
    if row.subject != subject:
        return None, "other"
    if (row.binding != binding or row.generation != generation or row.revoked_at is not None
            or row.last_used_at <= now - LIFETIME):
        return None, "ended"
    if row.confirmed_role == "member" and role == "owner":
        return row, "role"
    return row, None


def _make_room(conn, binding, subject, generation, now):
    # Rank only this person's at most 100 rows. Reclaim ended proofs before
    # live LRU: stale generations and revocations sort last; idle proofs
    # already sort behind live ones by last use. Never evict on reuse.
    conn.exec_driver_sql(
        "DELETE FROM remote_device_proofs WHERE id=("
        "SELECT id FROM remote_device_proofs WHERE binding=? AND subject=? "
        "ORDER BY (revoked_at IS NULL AND generation=?) DESC,last_used_at DESC,id DESC LIMIT 1 OFFSET ?)",
        (binding, subject, generation, _LIMIT - 1),
    )
    conn.exec_driver_sql(
        "DELETE FROM remote_device_proofs WHERE id IN (SELECT id FROM remote_device_proofs "
        "WHERE last_used_at<=? ORDER BY last_used_at LIMIT 32)", (now - LIFETIME,),
    )


def _role(claims, login_role):
    role = normalize_instance_role(claims["vibe_instance_role"])
    login_role = normalize_instance_role(login_role)
    if role not in ("member", "owner") or login_role not in ("member", "owner"):
        return None
    if role == "owner" and claims["vibe_instance_access_source"] != "owner":
        return None
    return "owner" if role == login_role == "owner" else "member"


def _page_due(cloud, identity, claims, value, headers):
    """Cheap skip only. No pool, bootstrapping, busy timeout or write reservation.

    One read snapshot by SID, digest and two exact state keys. A disappearing
    sign-in or a missed read never justifies a write. Recheck inside the writer.
    """
    now = int(time.time())
    binding, subject = identity["_device_binding"], identity["sub"]
    digest = _digest(cloud.session_secret, value) if value and re.fullmatch(r"[A-Za-z0-9_-]{43}", value) else None
    path = paths.get_sqlite_state_path().absolute()
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute(
            "SELECT s.login_role,s.kind,s.proof_id,p.id,p.last_used_at,p.renewed_at,o.value_json AS owner "
            "FROM remote_device_sessions s JOIN state_meta b ON b.key=? LEFT JOIN state_meta o ON o.key=? "
            "LEFT JOIN remote_device_proofs p ON p.digest=? AND p.binding=s.binding AND p.subject=s.subject "
            "AND p.generation=json_extract(b.value_json,'$.generation') AND p.revoked_at IS NULL "
            "WHERE s.session_id=? AND s.binding=? AND s.subject=? AND s.cookie_exp>? AND s.expires_at>?",
            (auth.INSTANCE_BINDING_STATE_META_KEY, _PREFIX + "owner", digest, identity["browser_session_id"],
             binding, subject, now, now),
        ).fetchone()
    if row is None or not (role := _role(claims, row["login_role"])):
        return False
    if role == "owner" and (not row["owner"] or json.loads(row["owner"])[0] != binding):
        return True
    if row["id"] is None:
        return row["kind"] != "desktop_app" and describe(headers)["kind"] != "desktop_app"
    return (row["id"] != row["proof_id"] or row["last_used_at"] <= now - DAY or row["renewed_at"] <= now - DAY)


def _observe(conn, cloud, identity, value, headers, callback, started):
    now = int(time.time())
    binding, subject, sid = identity["_device_binding"], identity["sub"], identity["browser_session_id"]
    if identity["exp"] <= now:
        return None
    # Recheck the committed sign-in in this writer. In particular a concurrent
    # logout, hand-over or pairing retirement cannot attach a proof afterwards.
    session = conn.exec_driver_sql(
        "SELECT signed_in_at,login_role,kind,display_name,proof_id FROM remote_device_sessions "
        "WHERE session_id=? AND binding=? AND subject=? AND cookie_exp>? AND expires_at>?",
        (sid, binding, subject, now, now),
    ).first()
    if not session:
        return None
    revoked, current, authorization = auth.live_authority_rows(conn, identity, now)
    if (revoked or not current or current["state"] != auth.INSTANCE_BINDING_STATE_READY
            or current["instance_kind"] != "personal" or current["instance_id"] != cloud.instance_id
            or not authorization or authorization["authorization_state"] != "current"):
        return None
    generation = current["generation"]
    claims = authorization["claims"]
    role = _role(claims, session.login_role)
    source = claims["vibe_instance_access_source"]
    if not role:
        return None
    if role == "owner":
        _owner_sign_in(conn, binding, subject, now, callback)
    # Persist once, not at startup. Reusing a proof never changes its cohort.
    first_start = _meta(conn, "start")
    if first_start is None:
        first_start = started
        _save(conn, "start", first_start, now)
    hint = describe(headers)
    kind, label = (hint["kind"], hint["display_name"]) if callback else (session.kind, session.display_name)
    desktop = kind == "desktop_app" or hint["kind"] == "desktop_app"
    if desktop and callback and headers.get("X-Avibe-Device-Proof") != "1":
        _count(conn, now, "desktop_without", "app_without")
        return None
    # Desktop opted in at the callback. A later WebView page or a self-report
    # never changes custody; an existing cookie can move into the app store.
    app = callback and desktop
    proof, reason = _check(conn, cloud.session_secret, value, binding, generation, subject, role, now)
    if desktop and not callback and not proof:
        return None  # Only the callback can enroll Desktop.
    if callback and reason:
        prior = conn.exec_driver_sql(
            "SELECT 1 FROM remote_device_proofs WHERE binding=? AND subject=? LIMIT 1", (binding, subject),
        ).scalar()
        if prior:
            bucket = "iphone_app" if kind == "iphone_app" else "browser"
            if desktop:
                bucket = "desktop_with" if value is not None else "desktop_without"
            _count(conn, now, bucket, reason)
    if proof:
        proof_id = proof.id
        renew = proof.renewed_at <= now - DAY
        if callback or renew or proof.last_used_at <= now - DAY:
            conn.exec_driver_sql(
                "UPDATE remote_device_proofs SET last_used_at=max(last_used_at,?),renewed_at=?,kind=?,display_name=?,"
                "custody=CASE WHEN ? THEN 'app' ELSE custody END WHERE id=?",
                (now, now if renew else proof.renewed_at, kind, label, app, proof_id),
            )
    else:
        _make_room(conn, binding, subject, generation, now)
        proof_id, value, renew = secrets.token_urlsafe(18), secrets.token_urlsafe(32), True
        conn.exec_driver_sql(
            "INSERT INTO remote_device_proofs(id,digest,binding,generation,subject,email,confirmed_role,access_source,"
            "kind,display_name,custody,first_used_at,last_used_at,renewed_at,preexisting) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (proof_id, _digest(cloud.session_secret, value), binding, generation, subject, identity["email"], role,
             source, kind, label, "app" if app else "cookie", now, now, now,
             not callback and session.signed_in_at < first_start),
        )
    if session.proof_id != proof_id:
        conn.exec_driver_sql("UPDATE remote_device_sessions SET proof_id=? WHERE session_id=?", (proof_id, sid))
    return value if renew else None


def observe(cloud, identity, value, headers, *, callback, started, claims=None):
    """Only return a cookie *after* commit. No pool checkout or busy wait."""
    from vibe.system_secrets import resolve_remote_access

    cloud, status = resolve_remote_access(cloud)
    if status.error or not cloud.session_secret:
        return None
    if not callback and not _page_due(cloud, identity, claims, value, headers):
        return None
    with try_admitted_sqlite_writer() as conn:
        return _observe(conn, cloud, identity, value, headers, callback, started)


def logout_target(config, value):
    """This pairing's presented cookie, even without a remaining session."""
    try:
        from vibe.system_secrets import resolve_remote_access

        cloud, status = resolve_remote_access(config)
        if not status.error and cloud.instance_kind == "personal" and cloud.session_secret and value and re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
            return binding_key(cloud.instance_id, cloud.session_secret), _digest(cloud.session_secret, value)
    except Exception:
        pass
    return None


def forget_cookie(target):
    if not target:
        return
    try:
        with try_admitted_sqlite_writer() as conn:
            end(conn, int(time.time()), cookie=target)
    except Exception:
        pass


def end(conn, now, *, binding=None, sid=None, selected=None, keeper=None, subject=None, address=False, cookie=None):
    """Optional participant in an existing revocation transaction. Never a veto, unless SQLite has
    lost that whole transaction: then the sign-out itself is gone, and its caller must hear of it."""
    try:
        with optional_step(conn):
            sql = "UPDATE remote_device_proofs SET revoked_at=? WHERE revoked_at IS NULL"
            if cookie is not None:
                conn.exec_driver_sql(sql + " AND binding=? AND digest=?", (now, *cookie))
                if sid is None:
                    return
            if sid is not None:
                conn.exec_driver_sql(sql + " AND id=(SELECT proof_id FROM remote_device_sessions WHERE session_id=?)",
                                     (now, sid))
            elif selected is not None:
                proofs = table("remote_device_proofs", column("id"), column("revoked_at"))
                ids = selected.with_only_columns(literal_column("proof_id"), maintain_column_froms=True)
                conn.execute(proofs.update().where(proofs.c.id.in_(ids), proofs.c.revoked_at.is_(None))
                             .values(revoked_at=now))
            elif keeper is not None:
                # Bulk includes sessions that ran out long ago. Exclude the
                # caller's proof even if another sign-in uses it as well.
                conn.exec_driver_sql(sql + " AND binding=? AND subject=? AND id IS NOT "
                                     "(SELECT proof_id FROM remote_device_sessions WHERE session_id=?)",
                                     (now, binding, subject, keeper))
            elif address:
                conn.exec_driver_sql(sql + " AND binding=? AND custody='cookie'", (now, binding))
            elif binding is not None:
                _end_binding(conn, binding, now)
            else:
                conn.exec_driver_sql(sql, (now,))  # Whole-root reset, including orphaned pairings.
    except StepFailed:
        # Do not log database exceptions or parameters. Failure can only
        # distort the quiet count; enforcement must not inherit this policy.
        try:
            with optional_step(conn):
                _count(conn, now, "storage", "end_failed")
        except StepFailed:
            pass
