"""Admission facts for an IM room speaking to an Agent or a Bot."""

from __future__ import annotations

from dataclasses import replace
import re
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.engine import Connection

from core.agent_input import im_dispatch_text, im_name
from core.input_admission import AdmittedInput, InputEnvelope, InputProvenance, InputSender, admit_input
from core.input_source import IM_PLATFORMS
from core.scheduled_tasks_models import ParsedSessionKey, build_session_key_for_context
from modules.im import MessageContext
from storage import message_deliveries, room_numbers
from storage.agent_session_rows import reserve_write_lock
from storage.models import scope_settings, scopes
from storage.settings_service import fill_dm_display_name, make_scope_id


# Never truncate or rewrite an address into a different, usable reply target.
_NATIVE_ID = re.compile(r"[a-zA-Z0-9_.@+~-]{1,256}")


def _sender_role(conn: Connection, platform: str, sender: str) -> str:
    row = conn.execute(
        select(scope_settings.c.enabled, scope_settings.c.role)
        .where(scope_settings.c.scope_id == make_scope_id(platform, "user", sender))
    ).first()
    if not row or not row.enabled:
        return "unbound"
    # Match Settings' reading of legacy admin rows. IM never authenticates an instance owner.
    return "admin" if str(row.role).lower() in {"admin", "owner"} else "member"


def _is_reply(context: MessageContext, platform: str) -> bool:
    """Thread roots and forum topics are addresses, not necessarily replies."""
    data = context.platform_specific or {}
    if platform == "telegram":
        message = data.get("raw_message") or {}
        parent = message.get("reply_to_message") or {}
        # Telegram also points ordinary topic posts at the topic creation event.
        topic = message.get("message_thread_id") or context.thread_id
        return bool(parent) and (not topic or str(parent.get("message_id")) != str(topic))
    if platform == "discord":
        return bool(getattr(getattr(data.get("message"), "reference", None), "message_id", None))
    if platform == "wechat":
        return any(item.get("ref_msg") for item in (data.get("message") or {}).get("item_list") or ())
    if platform == "lark":
        message = (data.get("event") or {}).get("message") or {}
        if message.get("parent_id"):
            return True
    return bool(context.thread_id and context.thread_id != context.message_id)


def im_address(context: MessageContext) -> ParsedSessionKey:
    address = build_session_key_for_context(context, include_thread=True)
    return replace(address, platform="lark") if address.platform == "feishu" else address


def bot_im_identity(context: MessageContext) -> tuple[ParsedSessionKey, str | None]:
    """Also checked before routing: an IM retry may arrive after unbinding."""
    address = im_address(context)
    # Both Deliveries and accepted Messages use the same room-qualified identity.
    return address, message_deliveries.native_dedupe_key(address.platform, context.message_id, scope_id=address.to_key())


def im_origin(
    conn: Connection, context: MessageContext, address: ParsedSessionKey, *,
    sender_name: str, channel_name: str | None, text: str,
) -> dict[str, Any] | None:
    """Capture native facts under the admission lock, never on dispatch or replay."""
    sender = context.user_id
    message_id = context.message_id
    ids = [sender, message_id, address.scope_id, context.channel_id]
    if address.thread_id is not None:
        ids.append(address.thread_id)
    if address.platform not in IM_PLATFORMS or not all(
        isinstance(value, str) and _NATIVE_ID.fullmatch(value) for value in ids
    ):
        return None
    origin = {
        "platform": address.platform,
        "room": address.to_key(),
        # A DM's room names the user, but a reaction needs the native chat.
        "channel_id": context.channel_id,
        "message_id": message_id,
        "sender_id": sender,
        "sender_name": sender_name,
        "role": _sender_role(conn, address.platform, sender),
        "is_reply": _is_reply(context, address.platform),
        "body_chars": len(text),
    }
    if not address.is_dm and (name := im_name(channel_name)):
        origin["channel_name"] = name
    return origin


def admit_bot_im_input(
    conn: Connection,
    context: MessageContext,
    *,
    session_id: str,
    sender_name: str,
    channel_name: str | None = None,
    text: str,
    attachments: list[dict[str, Any]] | None = None,
    delivery_id: str | None = None,
) -> AdmittedInput:
    """Reserve an already authorized input inside the caller's write transaction.

    The IM context supplies facts only. No raw adapter payload, routing override,
    recipient, or platform credentials travel to the Bot's execution context.
    """
    text = message_deliveries.human_text(text)
    if not message_deliveries.has_substantive_input(text, has_attachments=bool(attachments)):
        raise ValueError("Message contains no deliverable text or attachment")
    address, native_id = bot_im_identity(context)
    origin = im_origin(conn, context, address, sender_name=sender_name, channel_name=channel_name, text=text)
    if not origin:
        raise ValueError("Invalid IM origin")
    delivery_id = delivery_id or message_deliveries.new_delivery_id()
    # Its number stands in its line, also after a restart, and is what an answer names (``im_reply.answered``).
    reserve_write_lock(conn)
    if number := room_numbers.heard_in_app(conn, session_id, delivery_id):
        origin["number"] = number
    admitted = admit_room_input(conn, session_id, origin, native_id, text, delivery_id, attachments)
    if number and admitted.delivery["id"] != delivery_id:
        room_numbers.release(conn, number, delivery_id)  # The app has delivered it twice.
    if address.is_dm and admitted.delivery["id"] == delivery_id:
        fill_dm_display_name(conn, address.platform, context.user_id, sender_name)
        if address.platform == "wechat":
            return admitted
        # Index the latest admitted DM across threads, not a replay or the newest
        # lexical message id. The immutable origin remains the source of the chat id.
        conn.execute(scopes.update().where(scopes.c.id == address.session_scope).values(
            metadata_json=func.json_set(scopes.c.metadata_json, "$.last_bot_dm",
                                        func.json_object("room", origin["room"], "message_id", origin["message_id"])),
        ))
    return admitted


def admit_room_input(
    conn: Connection, session_id: str, origin: dict, native_id: str, text: str, delivery_id: str,
    attachments: list[dict[str, Any]] | None = None,
) -> AdmittedInput:
    """The adapter supplies trusted facts, never an execution route."""
    if origin["platform"] not in IM_PLATFORMS:
        raise ValueError("Invalid room platform")
    envelope = InputEnvelope(
        session_id=session_id,
        scope_id=None,
        sender=InputSender(kind="harness"),
        kind="harness",
        provenance=InputProvenance(source="im", origin="harness", native_message_id=native_id),
        text=text,
        dispatch_text=im_dispatch_text(origin, text),
        content={"attachments": attachments} if attachments else None,
        metadata={"scheduled_provenance": {"platform_specific": {"im_origin": origin}}},
        to_bot=True,
    )
    return admit_input(
        conn,
        envelope,
        delivery_id=delivery_id,
        dedupe_key=message_deliveries.native_dedupe_key(envelope.provenance.platform, native_id),
        reuse_existing=True,
    )
