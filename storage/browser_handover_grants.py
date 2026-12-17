"""Transaction helpers for browser consent and its execution owner."""

from sqlalchemy import column, insert, select, table, update

grants = table(
    "browser_handover_grants",
    *(column(name) for name in (
        "id", "request_id", "device_id", "link_epoch", "account_id", "account_session_id", "binding_id",
        "instance_id", "pairing_epoch", "key_fingerprint", "nonce_digest", "session_id", "root_turn_id",
        "owner_turn_id", "wait_started_at", "revision", "ended_reason", "ended_at",
    )),
)


def create(conn, values):
    conn.execute(insert(grants).values(**values))


def find(conn, *, hold_id=None, request_id=None):
    if hold_id is not None:
        condition = grants.c.id == hold_id
    elif request_id is not None:
        condition = grants.c.request_id == request_id
    else:
        raise ValueError("A grant identifier is required")
    return conn.execute(select(grants).where(condition)).mappings().one_or_none()


def active_for_device(conn, device_id):
    return conn.execute(select(grants).where(
        grants.c.device_id == device_id, grants.c.ended_reason.is_(None),
    )).mappings().one_or_none()


def active_for_session(conn, session_id):
    return conn.execute(select(grants).where(
        grants.c.session_id == session_id, grants.c.ended_reason.is_(None),
    )).mappings().all()


def change(conn, grant, **values):
    return conn.execute(update(grants).where(
        grants.c.id == grant["id"], grants.c.revision == grant["revision"], grants.c.ended_reason.is_(None),
    ).values(**values, revision=grant["revision"] + 1)).rowcount == 1


def end(conn, grant, reason, now):
    return change(conn, grant, ended_reason=reason, ended_at=now)


def end_links(conn, registry_links, predicate, now):
    """Record definitive removal while the registry generation is still present."""
    retired = select(registry_links.c.epoch).where(predicate)
    conn.execute(update(grants).where(
        grants.c.link_epoch.in_(retired), grants.c.ended_reason.is_(None),
    ).values(ended_reason="device_removed", ended_at=now, revision=grants.c.revision + 1))
