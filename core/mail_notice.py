"""Count-only mail notices. A waiting record is not a Delivery with stale text."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING

from sqlalchemy import select, union_all
from sqlalchemy.engine import Connection, Engine

from core.agent_input import mail_notice_text
from core.bots import bot_session_id
from core.inbox_events import bus
from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
from core.mail import NOTICE_DELIVERED, NOTICE_WAITING, _notice_id, _unread_count, mailbox_enabled
from core.runtime_work import RuntimeWorkItem
from storage import message_deliveries as deliveries
from storage.agent_session_rows import visible_bot_session_agent_id
from storage.models import message_deliveries, runtime_records as records, session_turns

if TYPE_CHECKING:
    from core.session_turns import SessionTurnManager

logger = logging.getLogger(__name__)


def _wake(engine: Engine, bot_handle: str) -> None:
    # No data in the hint. Losing it is harmless: the supervisor reconciles
    # durable markers on activation and on its normal periodic pass.
    try:
        with engine.connect() as conn:
            if not mailbox_enabled(conn) or not _owed(conn, bot_handle):
                return
        bus.publish("mail.updated", {})
    except Exception as exc:
        logger.warning("Mail notice wake deferred (%s)", type(exc).__name__)


def notify_arrival(engine: Engine, bot_handle: str) -> None:
    """Post-commit hint only. The letter transaction already armed the marker."""
    _wake(engine, bot_handle)


def after_read(engine: Engine, bot_handle: str) -> None:
    """Cancellation committed with the read. Never clear a later arrival here."""
    _wake(engine, bot_handle)


def _eligible(conn: Connection, bot: str) -> bool:
    return bool(mailbox_enabled(conn) and visible_bot_session_agent_id(conn, bot_session_id(bot)))


def _owed(conn: Connection, bot: str) -> bool:
    marker = conn.execute(select(records.c.record_type, records.c.payload_json).where(
        records.c.id == _notice_id(bot),
    )).first()
    if not marker or marker.record_type != NOTICE_DELIVERED:
        return bool(marker and marker.record_type == NOTICE_WAITING)

    # A claim may end before native acceptance. Leave live/requeued Deliveries
    # to their existing owner, and never replay an ambiguous or accepted start.
    delivery_id = json.loads(marker.payload_json).get("delivery_id")
    d = message_deliveries.c
    history = conn.scalar(select(d.delivery_history_json).where(
        d.id == delivery_id, d.session_id == bot_session_id(bot), d.state == "retired", d.message_id.is_(None),
    ))
    if not history:
        return False
    # Retirement clears turn_id on the Delivery; its claims retain the exact keys.
    turns = {event["turn_id"] for event in json.loads(history)["events"]
             if event.get("kind") == "start" and event.get("outcome") == "claimed"}
    t = session_turns.c
    return bool(turns) and turns == set(conn.scalars(select(t.id).where(
        t.id.in_(turns), t.state == "terminal", t.start_receipt_outcome == "not_written",
    )))


def _reserve(conn: Connection, bot: str) -> dict | None:
    # This runs under the P3 writer reservation, *after* the idle/FIFO guard.
    if not _eligible(conn, bot) or not _owed(conn, bot):
        return None
    count = _unread_count(conn, bot)
    if not count:
        return None
    delivery_id = deliveries.new_delivery_id()
    conn.execute(records.update().where(records.c.id == _notice_id(bot)).values(
        record_type=NOTICE_DELIVERED, updated_at=deliveries.turn_now_iso(),
        payload_json=json.dumps({"delivery_id": delivery_id}),
    ))
    text = mail_notice_text(count)
    envelope = InputEnvelope(
        session_id=bot_session_id(bot), scope_id=None, sender=InputSender("harness"), kind="harness",
        provenance=InputProvenance(source="harness", origin="harness", trigger="mail"),
        text=text, dispatch_text=text, to_bot=True,
        metadata={"scheduled_provenance": {"platform_specific": {"task_trigger_kind": "mail"}}},
    )
    return admit_input(conn, envelope, delivery_id=delivery_id).delivery


class MailNoticeHandler:
    def __init__(self, manager: SessionTurnManager):
        self.manager = manager

    def scan(self, *, limit: int, occupied: frozenset[str], cursor: str | None) -> tuple[list[RuntimeWorkItem], bool]:
        with self.manager._sqlite_engine().connect() as conn:
            if not mailbox_enabled(conn):
                return [], False
            key = records.c.record_key
            # Merge two indexed ranges rather than sorting the marker history.
            page = select(key).where(key > (cursor or ""))
            if occupied:
                page = page.where(key.not_in(occupied))
            query = union_all(page.where(records.c.record_type == NOTICE_WAITING),
                              page.where(records.c.record_type == NOTICE_DELIVERED))
            bots = conn.scalars(query.order_by(key).limit(limit + 1)).all()
            items = []
            for bot in bots[:limit]:
                sid = bot_session_id(bot)
                blocked = (not _owed(conn, bot) or not visible_bot_session_agent_id(conn, sid)
                           or deliveries.active_turn(conn, sid) is not None
                           or deliveries.ordering_head(conn, sid) is not None or not _unread_count(conn, bot))
                items.append(RuntimeWorkItem(bot, bot, cursor_only=blocked, rearm_after_process=len(bots) > limit))
            return items, len(bots) > limit

    async def process(self, item: RuntimeWorkItem) -> None:
        from core.session_turns import DeliveryRequest, IdleReservationDeferred

        bot = item.observation

        def still_enabled() -> bool:
            with self.manager._sqlite_engine().connect() as conn:
                return _eligible(conn, bot)

        if not await asyncio.to_thread(still_enabled):
            return
        try:
            await self.manager.deliver(DeliveryRequest(
                session_id=bot_session_id(bot), priority="p3", has_content=True,
                reserve_when_idle=lambda conn: _reserve(conn, bot),
            ))
        except IdleReservationDeferred:
            pass  # Lost the idle slot or the marker. Reconcile from durable state.
