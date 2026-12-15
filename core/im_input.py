"""Admission facts for an IM room speaking to a Bot in its Avibe Session."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.engine import Connection

from core.agent_input import im_dispatch_text
from core.input_admission import AdmittedInput, InputEnvelope, InputProvenance, InputSender, admit_input
from core.input_source import IM_PLATFORMS
from core.scheduled_tasks_models import build_session_key_for_context
from modules.im import MessageContext
from storage import message_deliveries
from storage.models import scope_settings
from storage.settings_service import make_scope_id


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


def _is_reply(context: MessageContext) -> bool:
    """Thread roots and forum topics are addresses, not necessarily replies."""
    data = context.platform_specific or {}
    if context.platform == "telegram":
        return bool((data.get("raw_message") or {}).get("reply_to_message"))
    if context.platform == "discord":
        return bool(getattr(getattr(data.get("message"), "reference", None), "message_id", None))
    if context.platform == "wechat":
        return any(item.get("ref_msg") for item in (data.get("message") or {}).get("item_list") or ())
    if context.platform in {"lark", "feishu"}:
        message = (data.get("event") or {}).get("message") or {}
        if message.get("parent_id"):
            return True
    return bool(context.thread_id and context.thread_id != context.message_id)


def admit_bot_im_input(
    conn: Connection,
    context: MessageContext,
    *,
    session_id: str,
    sender_name: str,
    text: str,
    attachments: list[dict[str, Any]] | None = None,
) -> AdmittedInput:
    """Reserve an already authorized input inside the caller's write transaction.

    The IM context supplies facts only. No raw adapter payload, routing override,
    recipient, or platform credentials travel to the Bot's execution context.
    """
    if not message_deliveries.has_substantive_input(text, has_attachments=bool(attachments)):
        raise ValueError("Message contains no deliverable text or attachment")
    address = build_session_key_for_context(context, include_thread=True)
    sender = context.user_id
    message_id = context.message_id
    ids = [sender, message_id, address.scope_id]
    if address.thread_id is not None:
        ids.append(address.thread_id)
    if address.platform not in IM_PLATFORMS or not all(
        isinstance(value, str) and _NATIVE_ID.fullmatch(value) for value in ids
    ):
        raise ValueError("Invalid IM origin")
    room = address.to_key()
    origin = {
        "platform": address.platform,
        "room": room,
        "message_id": message_id,
        "sender_id": sender,
        "sender_name": sender_name,
        "role": _sender_role(conn, address.platform, sender),
        "is_reply": _is_reply(context),
        "body_chars": len(text),
    }
    # Both Deliveries and accepted Messages enforce uniqueness. Use the same
    # room-qualified native identity at both boundaries, not the bare chat-local ID.
    native_id = message_deliveries.native_dedupe_key(address.platform, message_id, scope_id=room)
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
        delivery_id=message_deliveries.new_delivery_id(),
        dedupe_key=message_deliveries.native_dedupe_key(envelope.provenance.platform, native_id),
        reuse_existing=True,
    )
