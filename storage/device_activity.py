"""Instance-local device lifecycle history. Never accept arbitrary event payloads."""

from __future__ import annotations

import json

from sqlalchemy import select

from storage.models import device_activity_events as events

RETENTION_SECONDS = 90 * 86400
KINDS = frozenset({"signedIn", "firstSignedIn", "signedOut", "asked", "letIn", "keptOut", "guardOn", "guardOff", "passkeyMade", "passkeyRemoved", "remoteAccessOn", "remoteAccessOff"})


def record(conn, *, kind, binding, subject, device, now, actor=None, actor_subject=None, name=None, origin=None):
    """``name`` and ``origin`` stay readable after the device has left the list."""
    if kind not in KINDS:
        raise ValueError("invalid_device_event")
    detail = {key: value for key, value in (("name", name), ("ip", origin and origin.ip), ("country", origin and origin.country)) if value}
    conn.execute(
        events.insert().values(
            at=now,
            kind=kind,
            binding=binding,
            subject=subject,
            device_id=device,
            actor_id=actor,
            actor_subject=actor_subject,
            detail=json.dumps(detail) if detail else None,
        )
    )


def not_the_first(conn, *, binding, subject, device):
    """It said afterwards that it had been here before."""
    conn.execute(events.update().where(events.c.binding == binding, events.c.subject == subject, events.c.device_id == device,
                                       events.c.kind == "firstSignedIn").values(kind="signedIn", detail=None))


def prune(engine, now, cancel=None):
    """Short transactions, indexed by time; the controller calls this immediately on startup."""
    while cancel is None or not cancel.is_set():
        with engine.begin() as conn:
            batch = select(events.c.id).where(events.c.at <= now - RETENTION_SECONDS).order_by(events.c.at).limit(256)
            count = conn.execute(events.delete().where(events.c.id.in_(batch))).rowcount
        if count < 256:
            break
