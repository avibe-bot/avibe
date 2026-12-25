"""Owner topics. Run off the controller loop; dispatch only after the store returns."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import re
from typing import Iterator

from sqlalchemy import func, select, tuple_
from sqlalchemy.engine import Connection, Engine

from core.agent_input import im_name
from core.bots import bot_session_id, is_valid_handle
from core.im_input import admit_room_input
from core.im_reply import Refused, room_message_id
from core.message_output import DEFAULT_RESULT_MAX_CHARS
from core.ulid import ulid
from storage import message_deliveries as deliveries
from storage.agent_session_rows import reserve_write_lock, visible_bot_session_agent_id
from storage.models import agent_sessions, messages, scope_settings, topic_messages, topics
from storage.rooms_setting import topics_enabled
from storage.settings_service import SETTINGS_VERSION, make_scope_id, room_handles, upsert_scope


def auto_title(text: str) -> str:
    line = (text.splitlines() or [""])[0].strip()
    if not line:
        return "New topic"
    if len(line) <= 40 or line[39].isspace() or line[40].isspace():
        return line[:40].rstrip()
    # A long first word or an unspaced script still gets a useful title.
    return line[:40].rsplit(None, 1)[0]


def _validate_text(text: str) -> None:
    if (not isinstance(text, str) or not text.strip() or len(text) > DEFAULT_RESULT_MAX_CHARS
            or any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)):
        raise Refused("invalid_message")


def _room(topic_id: str) -> str:
    return make_scope_id("avibe", "channel", topic_id)


def _bot(handle: str, conn: Connection) -> str:
    if not is_valid_handle(handle):
        raise Refused("unknown_bot")
    sid = bot_session_id(handle)
    if not visible_bot_session_agent_id(conn, sid):
        if not conn.scalar(select(agent_sessions.c.id).where(agent_sessions.c.id == sid)):
            raise Refused("unknown_bot")
        raise Refused("bot_unavailable")
    return sid


def _topic(conn: Connection, topic_id: str, *, unread: bool = False):
    query = _with_unread() if unread else select(topics)
    row = conn.execute(query.where(topics.c.id == topic_id)).one_or_none()
    if row is None:
        raise Refused("topic_not_found")
    return row


def _with_unread():
    m = topic_messages.c
    count = select(func.count()).where(m.topic_id == topics.c.id, m.direction == "out", m.seq > topics.c.read_seq)
    return select(topics, count.scalar_subquery().label("unread"))


def _summary(row) -> dict:
    return {"id": row.id, "title": row.title, "title_source": row.title_source,
            "bot": json.loads(row.bot_handles_json)[0], "room": _room(row.id), "state": row.state,
            "created_at": row.created_at, "last_message_at": row.last_message_at,
            "preview": json.loads(row.last_preview_json) if row.last_preview_json else None,
            "unread": row.unread, "message_count": row.message_count}


def _message(row) -> dict:
    sender = {"kind": row.sender_kind, "name": row.sender_handle or "Owner"}
    if row.sender_handle:
        sender["handle"] = row.sender_handle
    item = {"id": row.id, "seq": row.seq, "direction": row.direction, "sender": sender, "text": row.text,
            "created_at": row.created_at, "content": json.loads(row.content_json)}
    if row.in_reply_to:
        item["in_reply_to"] = row.in_reply_to
    return item


def _append(conn: Connection, topic, message_id: str, text: str, now: str, *, delivery_id: str | None = None,
            bot: str | None = None, receipt_key: str | None = None, reply_to: str | None = None) -> dict:
    seq = topic.last_message_seq + 1
    direction = "out" if bot else "in"
    conn.execute(topic_messages.insert().values(
        id=message_id, topic_id=topic.id, seq=seq, direction=direction, sender_kind="bot" if bot else "owner",
        sender_handle=bot, text=text, content_json="{}", in_reply_to=reply_to, delivery_id=delivery_id,
        receipt_key=receipt_key, created_at=now))
    preview = {"direction": direction, "text": text[:120], "at": now}
    conn.execute(topics.update().where(topics.c.id == topic.id).values(
        last_message_seq=seq, message_count=topic.message_count + 1, last_message_at=now,
        updated_at=now, last_preview_json=json.dumps(preview)))
    return _message(conn.execute(select(topic_messages).where(topic_messages.c.id == message_id)).one())


def check_topic_destination(conn: Connection, topic_id: str, handle: str, reply_to: str | None) -> None:
    """After the switch and scope checks, verify the topic itself and its own reply witness."""
    topic = _topic(conn, topic_id)
    if json.loads(topic.bot_handles_json) != [handle]:
        raise Refused("not_bound")
    if topic.state != "open":
        raise Refused("topic_archived")
    m = topic_messages.c
    if reply_to and not conn.scalar(select(m.id).where(m.id == reply_to, m.topic_id == topic_id)):
        raise Refused("unknown_reply_to")


def publish_topic_message(publisher, topic_id: str, message: dict) -> None:
    """A refetch hint must never change a committed send's outcome."""
    try:
        publisher.publish("topic.updated", {"topic_id": topic_id, "seq": message["seq"], "direction": message["direction"]})
    except Exception:
        pass


def record_bot_reply(conn: Connection, topic_id: str, receipt: dict, *, receipt_key: str, text: str,
                     reply_to: str | None) -> dict | None:
    """Inside claim's write lock, after live destination authorization. Never commit separately."""
    if not topics_enabled(conn):
        raise Refused("topics_disabled")
    # Encode the pair in one unique, nullable column. The fixed-format
    # topic id has no colon; independent rooms can reuse the same claim key.
    receipt_key = f"{topic_id}:{receipt_key}"
    m = topic_messages.c
    if conn.scalar(select(m.id).where(m.receipt_key == receipt_key)):
        return
    _validate_text(text)
    topic = _topic(conn, topic_id)
    return _append(conn, topic, receipt["message_id"], text, deliveries.turn_now_iso(),
                   bot=json.loads(topic.bot_handles_json)[0], receipt_key=receipt_key, reply_to=reply_to)


def admit_owner_input(conn, sid, topic_id, room, title, message_id, text, *, invite_title=False,
                      attachments=None, voice=False):
    m = messages.c
    floor = conn.scalar(select(func.max(m.context_seq)).where(m.session_id == sid, m.context_seq.is_not(None)))
    origin = {"platform": "avibe", "room": room, "channel_id": topic_id, "message_id": message_id,
              "topic": im_name(title) or "New topic", "context_floor": floor or 0,
              "sender_id": "owner", "sender_name": "Owner", "role": "admin", "is_reply": False, "body_chars": len(text)}
    if invite_title:
        origin['invite_title'] = True
    native_id = deliveries.native_dedupe_key("avibe", message_id, scope_id=room)
    from storage.agent_session_rows import is_partner_topic
    prefix = deliveries.TOPIC_INPUT if is_partner_topic(topic_id) else ''
    return admit_room_input(conn, sid, origin, native_id, text, prefix + deliveries.new_delivery_id(),
                            attachments, owner_topic=True, voice=voice).delivery


def _post(conn: Connection, topic, text: str, now: str) -> dict:
    if topic.state != "open":
        raise Refused("topic_archived")
    handle, = json.loads(topic.bot_handles_json)
    sid = _bot(handle, conn)
    room = _room(topic.id)
    key = scope_settings.c.scope_id
    binding = conn.execute(select(scope_settings).where(key == room)).one_or_none()
    if binding is None:
        if topic.last_message_seq:
            raise Refused("not_bound")  # Never re-create a removed route.
        upsert_scope(conn, "avibe", "channel", topic.id, now=now)
        conn.execute(scope_settings.insert().values(
            scope_id=room, enabled=1, settings_version=SETTINGS_VERSION, created_at=now, updated_at=now,
            settings_json=json.dumps({"routing": {"bot_handles": [handle]}})))
    elif (not binding.enabled or binding.agent_name
          or room_handles(room, json.loads(binding.settings_json)) != [handle]):
        raise Refused("not_bound")
    message_id = room_message_id()
    delivery = admit_owner_input(conn, sid, topic.id, room, topic.title, message_id, text)
    item = _append(conn, topic, message_id, text, now, delivery_id=delivery["id"])
    return {"message": item, "dispatch": {"session_id": sid, "user_message_id": delivery["id"]}}


def _page_size(limit: int) -> None:
    if type(limit) is not int or not 1 <= limit <= 200:
        raise Refused("invalid_limit")


class TopicStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[Connection]:
        with self.engine.begin() as conn:
            if write:
                reserve_write_lock(conn)
            elif not conn.connection.driver_connection.in_transaction:
                # Legacy sqlite3 does not start a snapshot for SELECT. Keep the
                # watermark, last sequence and page consistent under a concurrent reply.
                conn.exec_driver_sql("BEGIN")
            if not topics_enabled(conn):
                raise Refused("topics_disabled")
            yield conn

    def create_topic(self, bot_handle: str, first_text: str) -> dict:
        with self._transaction(write=True) as conn:
            _validate_text(first_text)
            if not is_valid_handle(bot_handle):
                raise Refused("unknown_bot")
            topic_id = "top_" + ulid(datetime.now(timezone.utc))
            now = deliveries.turn_now_iso()
            conn.execute(topics.insert().values(
                id=topic_id, title=auto_title(first_text), title_source="auto", bot_handles_json=json.dumps([bot_handle]),
                state="open", created_at=now, updated_at=now, last_message_at=now, last_message_seq=0,
                message_count=0, read_seq=0))
            result = _post(conn, _topic(conn, topic_id), first_text, now)
            return {**result, "topic": _summary(_topic(conn, topic_id, unread=True))}

    def post_owner_message(self, topic_id: str, text: str) -> dict:
        with self._transaction(write=True) as conn:
            _validate_text(text)
            return _post(conn, _topic(conn, topic_id), text, deliveries.turn_now_iso())

    def update_topic(self, topic_id: str, *, title: str | None = None, state: str | None = None) -> dict:
        """Rename and/or archive or reopen in a single PATCH."""
        with self._transaction(write=True) as conn:
            topic = _topic(conn, topic_id)
            now = deliveries.turn_now_iso()
            changes = {}
            if title is not None:
                if (not isinstance(title, str) or not title.strip() or len(title) > 200 or len(title.splitlines()) > 1
                        or any(0xD800 <= ord(ch) <= 0xDFFF for ch in title)):
                    raise Refused("invalid_title")
                changes.update(title=title.strip(), title_source="user")
            if state is not None and state != topic.state:
                if state not in ("open", "archived"):
                    raise Refused("invalid_state")
                changes.update(state=state, archived_at=now if state == "archived" else None)
            if changes:
                conn.execute(topics.update().where(topics.c.id == topic_id).values(updated_at=now, **changes))
            return _summary(_topic(conn, topic_id, unread=True))

    def mark_read(self, topic_id: str, seq: int) -> dict:
        with self._transaction(write=True) as conn:
            if type(seq) is not int or seq < 0:
                raise Refused("invalid_cursor")
            topic = _topic(conn, topic_id)
            watermark = min(topic.last_message_seq, seq)
            if watermark > topic.read_seq:
                conn.execute(topics.update().where(topics.c.id == topic_id).values(
                    read_seq=watermark, updated_at=deliveries.turn_now_iso()))
            return _summary(_topic(conn, topic_id, unread=True))

    def list_topics(self, *, state: str = "open", bot: str | None = None, limit: int = 50,
                    cursor: str | None = None) -> dict:
        with self._transaction() as conn:
            _page_size(limit)
            if state not in ("open", "archived"):
                raise Refused("invalid_state")
            t = topics.c
            query = _with_unread().where(t.state == state)
            if bot is not None:
                if not is_valid_handle(bot):
                    raise Refused("unknown_bot")
                query = query.where(t.bot_handles_json == json.dumps([bot]))
            if cursor is not None:
                if not isinstance(cursor, str) or not re.fullmatch(
                    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z/top_[0-7][0-9A-HJKMNP-TV-Z]{25}", cursor
                ):
                    raise Refused("invalid_cursor")
                query = query.where(tuple_(t.last_message_at, t.id) < tuple(cursor.split("/")))
            rows = conn.execute(query.order_by(t.last_message_at.desc(), t.id.desc()).limit(limit + 1)).all()
            token = None
            if len(rows) > limit:
                last = rows[limit - 1]
                token = f"{last.last_message_at}/{last.id}"
            return {"topics": [_summary(row) for row in rows[:limit]], "next_cursor": token}

    def read_messages(self, topic_id: str, *, limit: int = 50, before: int | None = None,
                      after: int | None = None) -> dict:
        with self._transaction() as conn:
            _page_size(limit)
            if before is not None and after is not None:
                raise Refused("invalid_cursor")
            for seq in (before, after):
                if seq is not None and (type(seq) is not int or not 0 <= seq < 2**63):
                    raise Refused("invalid_cursor")
            topic = _topic(conn, topic_id, unread=True)
            m = topic_messages.c
            query = select(topic_messages).where(m.topic_id == topic_id)
            if after is not None:
                query = query.where(m.seq > after).order_by(m.seq)
            else:
                if before is not None:
                    query = query.where(m.seq < before)
                query = query.order_by(m.seq.desc())
            rows = conn.execute(query.limit(limit)).all()
            if after is None:
                rows.reverse()
            # Sequences are dense and history is never deleted.
            older = rows[0].seq if rows and rows[0].seq > 1 else None
            newer = rows[-1].seq if rows and rows[-1].seq < topic.last_message_seq else None
            return {"topic": _summary(topic), "messages": [_message(row) for row in rows],
                    "has_more_before": older is not None, "has_more_after": newer is not None,
                    "next_before": older, "next_after": newer}
