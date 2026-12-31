"""Read-through activity projection. Page the three sources independently after actor scoping."""

from contextlib import closing
import base64
from datetime import datetime, timezone
import json
import time

from sqlalchemy import and_, or_, select

from core.mobile_health_contract import METRICS
from storage.device_activity import RETENTION_SECONDS
from storage.device_functions import DeviceError, live_caller
from storage.mobile_store import MobileStore, mobile_store_path
from storage.models import (
    device_activity_events as events,
    device_health_links as links,
    device_schedule_links as schedule_links,
    system_schedule_operations as released_ops,
    system_schedule_attempts as released_attempts,
)
from storage.workbench_sessions_service import get_active_session


def instant(s):
    return datetime.fromtimestamp(s, timezone.utc)


def microseconds(iso):
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return int(dt.timestamp()) * 1000000 + dt.microsecond


def parse_cursor(raw):
    if raw is None:
        return None
    try:
        if not isinstance(raw, str) or len(raw) > 300:
            raise ValueError
        t, source, key = json.loads(base64.b64decode(raw, altchars=b"-_", validate=True))
        if (
            type(t) is not int
            or t < 0
            or t > 2**53
            or source not in ("e", "h", "s")
            or type(key) is not int
            or key < 1
            or key >= 2**63
        ):
            raise ValueError
        return t, source, key
    except (ValueError, TypeError, UnicodeError):
        raise DeviceError("invalid_activity_cursor", 400) from None


def window(cursor, source, quantum, stamp):
    """A source may timestamp only to seconds or millis. Floor before comparing ties."""
    ts, src, key = cursor
    return stamp(ts // quantum * quantum), 2**63 - 1 if ts % quantum or source < src else (key if source == src else 0)


def list_page(conn, viewer, context, instance, owner_email, *, limit, raw_cursor, device=None, health_only=False, health_identity=None, source=None, paired_activity=False):
    now = int(time.time())
    live_caller(conn, viewer, now)
    if not 1 <= limit <= 100:
        raise DeviceError("invalid_activity_limit", 400)
    cursor = parse_cursor(raw_cursor)
    binding, subject, owner, _ = viewer
    cutoff = now - RETENTION_SECONDS
    merged = []
    unavailable = False
    deferred = False
    schedule_available = True
    if paired_activity:
        from storage.device_cutover import CutoverNotReady, open_paired_source
        from storage.device_legacy_provider import serving_layout
        from storage.device_health_source import health_serving_pending
        layout = serving_layout(conn)
        deferred = layout == 'predecessor'
        schedule_available = layout != 'unavailable'
        if layout != 'paired' and health_only:
            raise DeviceError('device_channel_not_ready', 503)
        if deferred:
            from storage.device_legacy_provider import predecessor_health_absent
            unavailable = not predecessor_health_absent(conn)
        else:
            unavailable = not schedule_available or health_serving_pending(conn)
        if not deferred and not unavailable:
            try:
                source = open_paired_source(conn)
            except CutoverNotReady:
                unavailable = True

    def add(at, source, k, **fields):
        key = (at, source, k)
        merged.append((key, dict(id=f"{source}.{k}", at=instant(at / 1e6).isoformat(), **fields)))

    def page(stmt, ts, pk, source, q, stamp):
        if cursor:
            bound, tie = window(cursor, source, q, stamp)
            stmt = stmt.where(or_(ts < bound, and_(ts == bound, pk < tie)))
        return conn.execute(stmt.order_by(ts.desc(), pk.desc()).limit(limit + 1)).mappings()

    if not health_only:
        ops, attempts = released_ops, released_attempts
        if not deferred and (source is not None or paired_activity):
            # The released activity query is read-only. Point it at the two immutable
            # historical relations; do not recreate names usable by a released writer.
            from sqlalchemy import column, table
            from storage.device_cutover import PREFIX
            ops, attempts = (table(PREFIX + t.name, *(column(c.name, c.type) for c in t.columns)) for t in (ops, attempts))
        stmt = select(events).where(events.c.binding == binding, events.c.at > cutoff)
        if not owner:
            stmt = stmt.where(events.c.subject == subject)
        if device:
            stmt = stmt.where(events.c.device_id == device)
        for r in page(stmt, events.c.at, events.c.id, "e", 1000000, lambda t: t // 1000000):
            extra = (
                {"actor_device_id": r["actor_id"] if owner or r["actor_subject"] == subject else None}
                if r["kind"] in ("signedOut", "letIn", "keptOut", "guardOn", "guardOff", "passkeyRemoved")
                else {}
            )
            if r["detail"]:
                extra.update({key: value for key, value in json.loads(r["detail"]).items() if key in ("name", "ip", "country")})
            add(r["at"] * 1000000, "e", r["id"], kind=r["kind"], device_id=r["device_id"], **extra)

        stmt = (
            select(
                schedule_links.c.registry_activity_id,
                schedule_links.c.registry_device,
                schedule_links.c.registry_subject,
                ops.c.session_id,
                ops.c.kind,
                ops.c.created_at,
                ops.c.title,
                attempts.c.terminal_state,
            )
            .join_from(
                ops, schedule_links, schedule_links.c.operation_id == ops.c.operation_id,
            )
            .join_from(
                ops,
                attempts,
                and_(
                    ops.c.operation_id == attempts.c.operation_id,
                    attempts.c.action == "create",
                    attempts.c.generation == 1,
                ),
            )
            .where(
                schedule_links.c.registry_binding == binding,
                schedule_links.c.registry_activity_id.is_not(None),
                ops.c.created_at > instant(cutoff).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            )
        )
        if not owner:
            stmt = stmt.where(schedule_links.c.registry_subject == subject)
        if device:
            stmt = stmt.where(schedule_links.c.registry_device == device)
        schedule_rows = page(
            stmt,
            ops.c.created_at,
            schedule_links.c.registry_activity_id,
            "s",
            1000,
            lambda t: instant(t / 1e6).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        ) if schedule_available else ()
        for r in schedule_rows:
            extra = {}
            own = subject is not None and r["registry_subject"] == subject
            if not subject and owner_email:
                from storage.models import remote_device_sessions as sessions

                own = bool(
                    conn.scalar(
                        select(sessions.c.session_id)
                        .where(
                            sessions.c.binding == binding,
                            sessions.c.device_id == r["registry_device"],
                            sessions.c.subject == r["registry_subject"],
                            sessions.c.email.collate("NOCASE") == owner_email,
                            sessions.c.cookie_exp > now,
                            sessions.c.expires_at > now,
                        )
                        .limit(1)
                    )
                )
            if own:
                try:
                    get_active_session(conn, r["session_id"], authorization_context=context)
                    extra["label"] = r["title"]
                except LookupError:
                    pass
            add(
                microseconds(r["created_at"]),
                "s",
                r["registry_activity_id"],
                kind="alarmCreated" if r["kind"] == "alarm" else "reminderCreated",
                device_id=r["registry_device"],
                confirmed=r["terminal_state"] == "scheduled",
                **extra,
            )

    health_scope = health_identity if health_identity is not None else (
        {"id": instance, "owner": owner_email} if instance and owner_email else {}
    )
    if source is not None and (health_scope.get('id') != instance or not health_scope.get('owner_subject')):
        if health_only:
            raise DeviceError('device_access_forbidden',403)
        health_scope = {}
    if not deferred and not unavailable and owner and health_scope and (source is not None or mobile_store_path().exists()):
        # Verify the registry association before constructing any private store.
        stmt = select(links.c.mobile_id, links.c.device_id, links.c.linked_at).where(
            links.c.binding == binding, links.c.linked_at.is_not(None)
        )
        if source is not None:
            stmt = stmt.where(links.c.subject == health_scope['owner_subject'])
        if subject:
            stmt = stmt.where(links.c.subject == subject)
        if device:
            stmt = stmt.where(links.c.device_id == device)
        linked = {r.mobile_id: (r.device_id, r.linked_at) for r in conn.execute(stmt)}
        if linked:
            rows = _private_audits(linked, health_scope, cutoff, limit, cursor, source, required=health_only)
            unavailable = rows is None
            for r in rows or ():
                extra = {}
                if r["session_id"]:
                    try:
                        title = get_active_session(conn, r["session_id"], authorization_context=context).get("title")
                        if title:
                            extra["task"] = title
                    except LookupError:
                        pass
                kinds = json.loads(r["metrics"])
                add(
                    microseconds(r["at"]),
                    "h",
                    r["id"],
                    kind="healthRead",
                    device_id=linked[r["device_id"]][0],
                    data=[k for k in METRICS if k in kinds],
                    from_day=r["from_day"],
                    to_day=r["to_day"],
                    **extra,
                )
    merged.sort(key=lambda pair: pair[0], reverse=True)
    token = (
        base64.urlsafe_b64encode(json.dumps(merged[limit - 1][0]).encode()).decode() if len(merged) > limit else None
    )
    result = {"items": [item for _, item in merged[:limit]], "next_cursor": token}
    if unavailable:
        result['health_activity'] = 'unavailable'
    return result


def _private_audits(linked, scope, cutoff, limit, cursor, source, *, required):
    import sqlite3
    from core.mobile_health_contract import MobileError
    from storage.device_cutover_admission import CutoverNotReady
    try:
        store = source.existing_store() if source is not None else MobileStore()
        if store is None:
            return []
        with (closing(store.open_reader(5)) if source is not None else store.transaction()) as m:
            if source is not None:
                m.row_factory = sqlite3.Row
            sql = """WITH proof(mid,linked) AS (SELECT key,value FROM json_each(?))
                SELECT a.id,a.at,a.device_id,a.metrics,a.from_day,a.to_day,a.session_id FROM accesses a
                JOIN proof ON proof.mid=a.device_id AND a.at>=proof.linked JOIN devices d ON d.id=a.device_id
                WHERE d.instance_id=? """
            params = [json.dumps({k:v[1] for k,v in linked.items()}), scope['id']]
            if source is None:
                sql += 'AND d.owner_subject IS ? AND (d.owner_subject IS NOT NULL OR d.owner=?) '
                params.extend((scope.get('owner_subject'),scope['owner']))
            sql += "AND a.operation='health.read' AND a.caller!='local' AND a.at>?"
            params.append(instant(cutoff).isoformat())
            if cursor:
                bound, tie = window(cursor, 'h', 1, lambda t: instant(t / 1e6).isoformat())
                sql += ' AND (a.at<? OR (a.at=? AND a.id<?))'
                params.extend([bound,bound,tie])
            return m.execute(sql+' ORDER BY a.at DESC,a.id DESC LIMIT ?', (*params,limit+1)).fetchall()
    except (sqlite3.Error, OSError, CutoverNotReady, MobileError):
        if source is None or required:
            raise
        return None  # Optional private read failed; never describe it as zero matching audits.
