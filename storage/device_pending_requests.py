"""Read-only projection of pending alarm/reminder creates for the viewer's own devices."""
from __future__ import annotations

from datetime import datetime
import json
import time
from typing import Any

from sqlalchemy import select

from core import device_channel_release
from core.handlers import device_schedule as schedule
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as links, device_request_store as queue
from storage.device_cutover import CutoverNotReady, open_paired_source
from storage.device_functions import live_caller
from storage.device_health_retirement import paired
from storage.device_legacy_provider import serving_layout, serving_resolver
from storage.models import agent_sessions, remote_device_sessions, scopes
from storage.workbench_sessions_service import get_active_session

_PENDING_CREATE_OPS = ("alarm.create", "reminder.create")


def _parse_utc_epoch(iso: str | None) -> float | None:
    if not isinstance(iso, str) or not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _viewer_owns_link(conn, binding: str, viewer, owner_email: str | None, row: dict[str, Any], now: int) -> bool:
    _, subject, owner, _ = viewer
    if subject is not None:
        return row["subject"] == subject
    if not owner or not owner_email:
        return False
    return bool(
        conn.scalar(
            select(remote_device_sessions.c.session_id)
            .where(
                remote_device_sessions.c.binding == binding,
                remote_device_sessions.c.device_id == row["device_id"],
                remote_device_sessions.c.subject == row["subject"],
                remote_device_sessions.c.email.collate("NOCASE") == owner_email,
                remote_device_sessions.c.cookie_exp > now,
                remote_device_sessions.c.expires_at > now,
            )
            .limit(1)
        )
    )


def _session_summary(conn, session_id: str | None, context) -> dict[str, Any] | None:
    if not session_id:
        return None
    try:
        get_active_session(conn, session_id, authorization_context=context)
    except (LookupError, PermissionError):
        return None
    row = (
        conn.execute(
            select(
                agent_sessions.c.id,
                agent_sessions.c.title,
                agent_sessions.c.scope_id,
                scopes.c.platform,
                scopes.c.scope_type,
                scopes.c.native_id,
                scopes.c.display_name,
            )
            .select_from(agent_sessions.join(scopes, scopes.c.id == agent_sessions.c.scope_id, isouter=True))
            .where(agent_sessions.c.id == session_id)
            .limit(1)
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    platform = str(row["platform"] or "").strip()
    scope_kind = str(row["scope_type"] or "").strip()
    is_workbench = row["scope_id"] is None or platform == "avibe" or scope_kind == "project"
    title = row["title"]
    label = title if is_workbench else (row["display_name"] or row["native_id"] or title or session_id)
    return {
        "id": row["id"],
        "title": title,
        "label": label,
        "platform": platform or None,
        "scope_kind": scope_kind or None,
        "is_workbench": is_workbench,
    }


def list_pending(
    conn,
    viewer,
    context,
    instance: str,
    owner_email: str | None,
    *,
    pairing_epoch: str | None = None,
    source=None,
) -> list[dict[str, Any]]:
    now = time.time()
    now_int = int(now)
    live_caller(conn, viewer, now_int)
    if not device_channel_release.SHIPS_V1 or not instance:
        return []
    binding = viewer[0]
    if source is None:
        if serving_layout(conn) != "paired":
            return []
        try:
            source = open_paired_source(conn)
        except CutoverNotReady:
            return []
    marker = schedule._incarnation(conn)
    if marker is None:
        return []

    c = links.links.c
    link_where = (
        (c.instance_id == instance)
        & (c.binding == binding)
        & c.credential_hash.is_not(None)
    )
    if pairing_epoch:
        link_where = link_where & (c.pairing_epoch == pairing_epoch)
    owned_links = [
        row
        for row in links.read_links(conn, link_where, now_int)
        if row["link_state"] == "usable" and _viewer_owns_link(conn, binding, viewer, owner_email, row, now_int)
    ]
    if not owned_links:
        return []

    items: list[tuple[float, str, dict[str, Any]]] = []
    try:
        with queue.snapshot(marker, source=paired(conn, serving_resolver(lambda _c: source))) as private:
            for link in owned_links:
                sql = (
                    "SELECT * FROM channel_requests "
                    "WHERE epoch=? AND device_id=? AND instance_id=? AND subject=? "
                    "AND operation IN (?,?) AND state IN (?,?) AND ended IS NULL AND deadline > ? "
                    "ORDER BY created DESC, id DESC"
                )
                rows = private.execute(
                    sql,
                    (
                        link["epoch"],
                        link["device_id"],
                        instance,
                        link["subject"],
                        *_PENDING_CREATE_OPS,
                        *queue.PENDING,
                        now,
                    ),
                ).fetchall()
                for raw in rows:
                    req = dict(raw)
                    if not schedule._on(conn, link) or not schedule._schedule_allowed(conn, link, req):
                        continue
                    try:
                        args = json.loads(req["args"])
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(args, dict):
                        continue
                    title = args.get("title")
                    fire_at = args.get("fire_at")
                    time_zone = args.get("time_zone")
                    fire_epoch = _parse_utc_epoch(fire_at)
                    if (
                        not isinstance(title, str)
                        or not title.strip()
                        or fire_epoch is None
                        or fire_epoch <= now
                        or not isinstance(time_zone, str)
                        or not time_zone
                    ):
                        continue
                    session = _session_summary(conn, req.get("session_id"), context)
                    item = {
                        "id": req["id"],
                        "operation": req["operation"],
                        "kind": "alarm" if req["operation"] == "alarm.create" else "reminder",
                        "title": title,
                        "fire_at": fire_at,
                        "time_zone": time_zone,
                        "device_id": req["device_id"],
                        "device_name": req["device_name"],
                        "state": req["state"],
                        "created_at": queue._instant(req["created"]),
                        "expires_at": queue._instant(req["deadline"]),
                        "session": session,
                    }
                    items.append((float(req["created"]), str(req["id"]), item))
    except MobileError:
        return []

    items.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    return [entry[2] for entry in items]
