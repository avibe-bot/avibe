"""Transaction helpers for browser consent and its execution owner."""

from sqlalchemy import insert, select, update

from storage.models import browser_handover_grants as grants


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


def for_owner(conn, session_id, turn_id):
    return conn.execute(select(grants).where(
        grants.c.session_id == session_id, grants.c.owner_turn_id == turn_id,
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


def settle_turn(conn, turn, *, terminal_at, now, restart_cut, cancelled):
    """Apply lifecycle settlement in the transaction that ends the exact owner."""
    from storage.models import agent_sessions

    rows = [row for row in active_for_session(conn, turn["session_id"]) if row["owner_turn_id"] == turn["id"]]
    if not rows:
        return []
    status = conn.scalar(select(agent_sessions.c.status).where(agent_sessions.c.id == turn["session_id"]))
    parked = []
    for row in rows:
        if cancelled or status != "active":
            end(conn, row, "round_finished", now)
        elif row["wait_started_at"] is None:
            if restart_cut:
                if change(conn, row, wait_started_at=terminal_at):
                    parked.append(row["id"])
            else:
                end(conn, row, "round_finished", now)
    return parked
