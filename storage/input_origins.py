"""Private input provenance for a durable Run or Turn; never routing authority."""

from collections.abc import Callable
from dataclasses import dataclass
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.engine import Connection

from storage import message_deliveries as deliveries
from storage.models import agent_runs

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class InputOrigin:
    session_id: str
    turn_id: str | None
    delivery_ids: tuple[str, ...]
    here: str | None


def _retry_source(row: dict[str, Any]) -> str | None:
    # A fresh retry Delivery continues the source Turn. A retained retry
    # reuses its original Delivery and only appends an action to its history.
    event = deliveries.initial_delivery_event(row)
    if (
        event.get("kind") == deliveries.FAILURE_RETRY_HISTORY_KIND
        and event.get("delivery_ids") == [row["id"]]
        and isinstance(source := event.get("source_turn_id"), str)
    ):
        return source
    return None


def _origin(
    conn: Connection, session_id: str, turn_id: str | None, rows: list[dict[str, Any]],
) -> InputOrigin | None:
    originals = []
    for row in rows:
        carry = deliveries.turn_carry(row)
        if carry is not None:
            original_id = carry.get("original_id")
            if not isinstance(original_id, str) or original_id == row["id"]:
                return None
            original = deliveries.get_delivery(conn, original_id)
            if original is None or deliveries.turn_carry(original) is not None:
                return None
            row = original
        if row["session_id"] != session_id:
            return None
        originals.append(row)
    devices = {deliveries.delivery_input_device(row) for row in originals}
    return InputOrigin(
        session_id, turn_id, tuple(row["id"] for row in originals),
        devices.pop() if len(devices) == 1 else None,
    )


def _for_turn(conn: Connection, turn_id: str, *, session_id: str) -> InputOrigin | None:
    seen: set[str] = set()
    while turn_id not in seen:
        seen.add(turn_id)
        turn = deliveries.get_turn(conn, turn_id)
        if turn is None or turn["session_id"] != session_id:
            return None
        rows = deliveries.initial_deliveries_for_turn(conn, turn_id)
        if not rows:
            rows = deliveries.historical_initial_deliveries(conn, turn)
        if not rows or rows[0]["id"] != turn["initial_delivery_id"]:
            return None
        if any(row["session_id"] != session_id for row in rows):
            return None
        source = _retry_source(rows[0]) if len(rows) == 1 else None
        if source is None:
            return _origin(conn, session_id, turn_id, rows)
        turn_id = source
    return None


def _for_run(conn: Connection, run_id: str, *, session_id: str) -> InputOrigin | None:
    delivery_id = conn.scalar(select(agent_runs.c.delivery_id).where(
        agent_runs.c.id == run_id, agent_runs.c.session_id == session_id,
    ))
    row = deliveries.get_delivery(conn, delivery_id) if delivery_id else None
    if row is None or row["session_id"] != session_id:
        return None
    if (source := _retry_source(row)) is not None:
        return _for_turn(conn, source, session_id=session_id)
    return _origin(conn, session_id, row.get("turn_id"), [row])


def _read_optional(conn: Connection, lookup: Callable[[], InputOrigin | None]) -> InputOrigin | None:
    try:
        with conn.begin_nested():
            return lookup()
    except Exception as error:
        # Input origin is not part of starting or settling a Run. A failure
        # makes routing evidence unavailable, not the Run itself.
        logger.warning("Stored device input origin unavailable (%s)", type(error).__name__)
        return None


def for_turn(conn: Connection, turn_id: str, *, session_id: str) -> InputOrigin | None:
    """Read the initial input(s), following only durable same-Session retry edges."""
    return _read_optional(conn, lambda: _for_turn(conn, turn_id, session_id=session_id))


def for_run(conn: Connection, run_id: str, *, session_id: str) -> InputOrigin | None:
    """Read the Run's own input; delegation is not continuation provenance."""
    return _read_optional(conn, lambda: _for_run(conn, run_id, session_id=session_id))
