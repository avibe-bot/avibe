"""Optional request storage scoped to the connection that received the offer."""

from sqlalchemy import column, delete, insert, select, table, update

requests = table(
    "browser_handover_requests",
    column("id"),
    column("connection_id"),
    column("device_id"),
    column("account_id"),
    column("session_id"),
    column("run_chain_id"),
    column("target"),
    column("expires_at"),
    column("instance_name"),
    column("chat_title"),
    column("state"),
)


def create(conn, values):
    conn.execute(insert(requests).values(**values, state="pending"))


def read(conn, request_id):
    return conn.execute(select(requests).where(requests.c.id == request_id)).mappings().one_or_none()


def settle(conn, request_id, state):
    conn.execute(update(requests).where(requests.c.id == request_id).values(state=state, chat_title=None))


def disconnect(conn, connection_id):
    conn.execute(delete(requests).where(requests.c.connection_id == connection_id))


def cancel_pending_devices(conn, device_ids):
    conn.execute(update(requests).where(
        requests.c.device_id.in_(device_ids), requests.c.state == "pending",
    ).values(state="request_cancelled", chat_title=None))
