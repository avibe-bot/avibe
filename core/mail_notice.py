"""Count-only mail notices. A waiting record is not a Delivery with stale text."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import or_, select, union
from sqlalchemy.engine import Connection, Engine

from config.v2_config import hub_supply_block
from core import mail_failures, mail_lines, mail_names
from core.agent_input import mail_failure_notice_text, mail_notice_text
from core.bots import BOT_BACKEND
from storage.agent_session_rows import bot_session_id_for_handle, reserve_write_lock
from core.inbox_events import bus
from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
from core.mail import NOTICE_DELIVERED, NOTICE_WAITING, _has_unread, _notice_id, _telling, _unread_count, _unread_outside, mailbox_enabled, numbered
from core.runtime_work import RuntimeWorkItem
from storage import message_deliveries as deliveries
from storage.agent_session_rows import visible_bot_session_agent_id
from storage.background_turn_runs import run_update_event_transaction
from storage.models import mail_letters as letters, message_deliveries, runtime_records as records, session_turns

if TYPE_CHECKING:
    from core.session_turns import SessionTurnManager

NOTICE_MAX_RENOTICES = 3
_NOTICE_RENOTICE_COUNT = "renotice_count"
_NOTICE_CYCLE_LAST_LETTER = "cycle_last_letter"


def _marker_payload(raw: str | None) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _count_value(payload: dict, key: str) -> int | None:
    value = payload.get(key)
    return value if type(value) is int and value >= 0 else None


def _latest_unread_letter(conn: Connection, bot: str) -> dict | None:
    query = numbered(bot, True).add_columns(letters.c.date).where(_telling())
    row = conn.execute(query.order_by(letters.c.date.desc(), letters.c.id.desc()).limit(1)).first()
    return {"date": row.date, "id": row.id} if row else None


def _has_newer_unread_letter(conn: Connection, bot: str, boundary: object, *, terminal_at: str | None = None) -> bool:
    latest = _latest_unread_letter(conn, bot)
    if not latest:
        return False
    if terminal_at is not None:
        # Mail uses UTC isoformat(), Turns use Z. A delayed scan must not
        # mistake an arrival during the notice Turn for one after it ended.
        try:
            ended = datetime.fromisoformat(terminal_at.replace("Z", "+00:00"))
            if datetime.fromisoformat(latest["date"]) <= ended:
                return False
        except (TypeError, ValueError):
            return False  # Bad timestamps must not block reconciliation for other Bots.
        if boundary is None:  # Pre-counter markers only stored the Delivery ID.
            return True
    if not isinstance(boundary, dict):
        return False
    date, letter_id = boundary.get("date"), boundary.get("id")
    if not isinstance(date, str) or not isinstance(letter_id, str):
        return False
    return (latest["date"], latest["id"]) > (date, letter_id)


def _retired_unseen_delivery(conn: Connection, bot: str, delivery_id: str) -> bool:
    d = message_deliveries.c
    history = conn.scalar(select(d.delivery_history_json).where(
        d.id == delivery_id, d.session_id == bot_session_id_for_handle(conn, bot), d.state == "retired", d.message_id.is_(None),
    ))
    if not history:
        return False
    turns = {
        event["turn_id"] for event in _marker_payload(history).get("events", [])
        if isinstance(event, dict) and event.get("kind") == "start" and event.get("outcome") == "claimed"
    }
    if not turns:
        return False
    t = session_turns.c
    unseen = or_(t.start_receipt_outcome.is_(None), t.start_receipt_outcome == "not_written")
    return turns == set(conn.scalars(select(t.id).where(
        t.id.in_(turns), t.state == "terminal", unseen,
    )))

logger = logging.getLogger(__name__)


def wake_lane() -> None:
    """Best-effort only: a later scan reconciles durable markers."""
    try:
        bus.publish("mail.updated", {})
    except Exception as exc:
        logger.warning("Mail notice wake deferred (%s)", type(exc).__name__)


def notify_arrival(engine: Engine, bot_handle: str) -> None:
    # No data in the hint. Losing it is harmless: the supervisor reconciles
    # durable markers on activation and on its normal periodic pass.
    try:
        with engine.connect() as conn:
            if not mailbox_enabled(conn) or not _owed(conn, bot_handle) or not _has_unread(conn, bot_handle):
                return
        wake_lane()
    except Exception as exc:
        logger.warning("Mail notice wake deferred (%s)", type(exc).__name__)


def _eligible(conn: Connection, bot: str) -> bool:
    return bool(mail_names.letters_released(conn) and visible_bot_session_agent_id(conn, bot_session_id_for_handle(conn, bot))
                and (mail_names.open_generation(conn) or conn.scalar(mail_lines.pending(bot))))


def _owed(conn: Connection, bot: str, *, failed: bool = False) -> bool:
    marker = conn.execute(select(records.c.record_type, records.c.payload_json).where(
        records.c.id == (mail_failures.marker_id(bot) if failed else _notice_id(bot)),
    )).first()
    waiting, delivered = (mail_failures.WAITING, mail_failures.DELIVERED) if failed else (NOTICE_WAITING, NOTICE_DELIVERED)
    if not marker or marker.record_type != delivered:
        return bool(marker and marker.record_type == waiting)

    payload = _marker_payload(marker.payload_json)
    delivery_id = payload.get("delivery_id")
    if not isinstance(delivery_id, str) or not delivery_id:
        return False
    boundary = payload.get(_NOTICE_CYCLE_LAST_LETTER)
    if _retired_unseen_delivery(conn, bot, delivery_id):
        renotices = _count_value(payload, _NOTICE_RENOTICE_COUNT) or 0
        return renotices < NOTICE_MAX_RENOTICES or (not failed and _has_newer_unread_letter(conn, bot, boundary))
    if failed:
        return False  # No reminder, even on a new failure, until a sent listing.

    # Acceptance rules out automatic retries. Only a new arrival after this
    # particular Turn ended can spend the next slot in the same retry budget.
    d, t = message_deliveries.c, session_turns.c
    terminal_at = conn.scalar(select(t.terminal_at).join_from(
        message_deliveries, session_turns, t.id == d.turn_id,
    ).where(
        d.id == delivery_id, d.session_id == bot_session_id_for_handle(conn, bot), d.state == "accepted",
        t.session_id == d.session_id, t.state == "terminal", t.start_receipt_outcome == "accepted",
    ))
    return bool(terminal_at) and _has_newer_unread_letter(conn, bot, boundary, terminal_at=terminal_at)


def _next_notice(conn: Connection, bot: str) -> str | None:
    if _owed(conn, bot, failed=True) and mail_failures.has_unseen(conn, bot):
        return mail_failures.marker_id(bot)
    if _owed(conn, bot) and _has_unread(conn, bot):
        return _notice_id(bot)
    return None


def _reserve(conn: Connection, bot: str) -> dict | None:
    # This runs under the P3 writer reservation, *after* the idle/FIFO guard.
    if not _eligible(conn, bot):
        return None
    again = mail_lines.given_back(conn, bot)
    if line := mail_lines.take(conn, bot):
        return _admit(conn, bot, line, deliveries.new_delivery_id(), again=again)
    marker_id = _next_notice(conn, bot)
    if marker_id is None:
        return None
    failed = marker_id == mail_failures.marker_id(bot)
    count = mail_failures.count(conn, bot) if failed else _unread_count(conn, bot)
    if not count:
        return None
    latest = None if failed else _latest_unread_letter(conn, bot)
    if not failed and latest is None:
        return None
    marker = conn.execute(select(records.c.record_type, records.c.payload_json).where(
        records.c.id == marker_id,
    )).first()
    delivered = mail_failures.DELIVERED if failed else NOTICE_DELIVERED
    payload = _marker_payload(marker.payload_json if marker else None)
    previous = _count_value(payload, _NOTICE_RENOTICE_COUNT) or 0
    if marker is not None and marker.record_type == delivered and previous < NOTICE_MAX_RENOTICES:
        renotices = previous + 1
    else:
        renotices = 0
    delivery_id = deliveries.new_delivery_id()
    conn.execute(records.update().where(records.c.id == marker_id).values(
        record_type=delivered, updated_at=deliveries.turn_now_iso(),
        payload_json=json.dumps({
            "delivery_id": delivery_id,
            _NOTICE_RENOTICE_COUNT: renotices,
            _NOTICE_CYCLE_LAST_LETTER: latest,
        }),
    ))
    if failed:
        arrived = mail_failures.arrived(conn, bot)
        text = mail_failure_notice_text(count - arrived, arrived)
    else:
        outside, unproven = _unread_outside(conn, bot)
        text = mail_notice_text(count, outside=outside, unproven=unproven)
    return _admit(conn, bot, text, delivery_id)


def _admit(conn: Connection, bot: str, text: str, delivery_id: str, *, again: bool = False) -> dict:
    envelope = InputEnvelope(
        session_id=bot_session_id_for_handle(conn, bot), scope_id=None, sender=InputSender("harness"), kind="harness",
        provenance=InputProvenance(source="harness", origin="harness", trigger="mail"),
        text=text, dispatch_text=text, to_bot=True,
        metadata={"scheduled_provenance": {"platform_specific": {"task_trigger_kind": "mail", **({"again": True} if again else {})}}},
    )
    return admit_input(conn, envelope, delivery_id=delivery_id).delivery


def _stuck(head: dict | None) -> bool:
    """A notice of ours that went out while there was no model, as every one did before 3.3.1. It was refused, and stands in front until
    somebody presses Send now: no letter after it wakes the partner. Never one that has been taken back before."""
    from modules.agents.model_hub import HUB_DISABLED_RETRY_REASON, SUPPLY_REFUSAL_RETRY_REASON

    held = deliveries.explicit_start_retry_receipt(head) if head and head["state"] == "queued" else None
    if not held or held.get("reason") not in (SUPPLY_REFUSAL_RETRY_REASON, HUB_DISABLED_RETRY_REASON):
        return False
    origin = deliveries.scheduled_delivery_provenance(deliveries.delivery_payload(head))
    return bool(origin and origin["platform_specific"].get("task_trigger_kind") == "mail" and not origin["platform_specific"].get("again"))


def _take_back(manager: SessionTurnManager, conn: Connection, bot: str) -> None:
    """It is owed again, and goes out like any other: to an idle partner, and with what is unread by then. A count has its marker, which
    says how often it may be repeated. A line has only itself."""
    sid = bot_session_id_for_handle(conn, bot)
    head = deliveries.ordering_head(conn, sid)
    if not _stuck(head) or not manager._retire_delivery_not_written(conn, sid, head["id"], reason="mail_notice_taken_back"):
        return
    markers = conn.scalars(select(records.c.payload_json).where(records.c.id.in_((_notice_id(bot), mail_failures.marker_id(bot)))))
    if head["id"] not in {_marker_payload(raw).get("delivery_id") for raw in markers}:
        at = datetime.fromisoformat(head["submitted_at"].replace("Z", "+00:00")).isoformat()  # As the lines write it: they are put in order as text.
        mail_lines.give_back(conn, bot, head["dispatch_text"], at)


class MailNoticeHandler:
    def __init__(self, manager: SessionTurnManager):
        self.manager, self._blind, self._none_stuck = manager, False, False

    def _no_model(self) -> bool:
        """Whether no partner has a model to run on now. What is owed then stays owed, and goes out with the first pass after there is one."""
        hub = getattr(getattr(self.manager.controller, "model_hub_service", None), "store", None)
        try:
            block = hub_supply_block(BOT_BACKEND, hub.load() if hub is not None else None)
        except Exception as exc:  # Nobody could look, which is no yes. A scan that raises would come again each second.
            if not self._blind:
                logger.warning("Mail notices wait: whether there is a model could not be read (%s)", type(exc).__name__)
            self._blind = True
            return True
        self._blind = False
        return block is not None

    def _stuck_bots(self, conn: Connection) -> list[str]:
        """Whose own line stands refused in front, with nothing else that would tell of it. No new one comes about: it is looked for
        after a start, until a pass finds none."""
        if self._none_stuck:
            return []
        names = mail_names.names.c
        found = [bot for bot in conn.scalars(select(names.bot).where(names.closed_at.is_(None)).distinct())
                 if _stuck(deliveries.ordering_head(conn, bot_session_id_for_handle(conn, bot)))]
        self._none_stuck = not found
        return found

    def scan(self, *, limit: int, occupied: frozenset[str], cursor: str | None) -> tuple[list[RuntimeWorkItem], bool]:
        with self.manager._sqlite_engine().connect() as conn:
            if not mail_names.letters_released(conn):
                return [], False
            # A closed mailbox can still owe a line, but never an unread count.
            ordinary = bool(mail_names.open_generation(conn))

            def page(key):
                return select(key.label("bot")).where(key > (cursor or ""), key.not_in(occupied) if occupied else True)

            work = mail_lines.work.c
            lines = page(work.local_instance_id).where(work.backend_origin == "", work.kind == "notice").distinct()
            query = lines
            if ordinary:
                stuck = self._stuck_bots(conn)
                query = union(lines, *(page(records.c.record_key).where(records.c.record_type == kind) for kind in (
                    NOTICE_WAITING, NOTICE_DELIVERED, mail_failures.WAITING, mail_failures.DELIVERED)),
                    *([page(mail_names.names.c.bot).where(mail_names.names.c.bot.in_(stuck))] if stuck else []))
            bots = conn.scalars(query.order_by("bot").limit(limit + 1)).all()
            items, waits = [], None
            for bot in bots[:limit]:
                sid = bot_session_id_for_handle(conn, bot)
                owed = not ordinary or conn.scalar(mail_lines.pending(bot)) or _next_notice(conn, bot)
                head = deliveries.ordering_head(conn, sid)
                blocked = (not (owed if head is None else _stuck(head)) or not visible_bot_session_agent_id(conn, sid)
                           or deliveries.active_turn(conn, sid) is not None)
                if not blocked:  # Asked only where something would go out now, and once in a pass.
                    blocked = waits = self._no_model() if waits is None else waits
                items.append(RuntimeWorkItem(bot, bot, cursor_only=blocked, rearm_after_process=len(bots) > limit))
            return items, len(bots) > limit

    async def process(self, item: RuntimeWorkItem) -> None:
        from core.session_turns import DeliveryRequest, IdleReservationDeferred

        bot = item.observation

        def resolve_session() -> str | None:
            engine = self.manager._sqlite_engine()
            with engine.connect() as conn:
                if not _eligible(conn, bot):
                    return None
                sid = bot_session_id_for_handle(conn, bot)
                stuck = _stuck(deliveries.ordering_head(conn, sid))
            if stuck:
                with run_update_event_transaction(engine) as conn:
                    reserve_write_lock(conn)
                    _take_back(self.manager, conn, bot)
            return sid

        sid = await asyncio.to_thread(resolve_session)
        if not sid:
            return
        try:
            await self.manager.deliver(DeliveryRequest(
                session_id=sid, priority="p3", has_content=True,
                reserve_when_idle=lambda conn: _reserve(conn, bot),
            ))
        except IdleReservationDeferred:
            pass  # Lost the idle slot or the marker. Reconcile from durable state.
