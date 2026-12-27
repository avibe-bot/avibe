"""``vibe send --react``: a partner puts an emoji on a message of the user, and nobody is notified."""
from __future__ import annotations

import logging

from core import reactions
from core.bots import bot_handle_for_session_id
from core.caller_context import caller_context_from_env
from core.handlers.room_revisions import _refused, _scope
from core.reaction_emojis import EYES, known
from core.send_address import AddressError, parse_address
from core.speech import stopped
from core.vibe_agents import VibeAgentAccessError
from storage import message_deliveries, messages_service, message_reactions
from storage.agent_session_rows import reserve_write_lock
from storage.background_turn_runs import run_update_event_transaction
from storage.rooms import person_of, place
from storage.topic_list import put_away, put_away_for
from vibe.authorization import InstanceAuthorizationError, default_authorization_context


def _locked(conn, bot_sid: str, ref: str, emoji: str) -> dict:
    handle = bot_handle_for_session_id(bot_sid)
    try:
        author = _scope(conn, bot_sid) if handle else None
    except (LookupError, InstanceAuthorizationError, VibeAgentAccessError):
        return _refused("not_owner")
    if not author:
        return _refused("not_partner")
    try:
        address = parse_address(ref)
    except AddressError:
        return _refused("invalid_request")
    chat = bot_sid if address.name == handle else address.name
    if not address.answers or (chat != bot_sid and person_of(conn, chat) != bot_sid):
        return _refused("not_his")
    if chat != bot_sid and put_away(conn, [chat]):
        facts = put_away_for(conn, default_authorization_context(), [chat])
        return _refused("room_archived", **(facts[0] if facts else {"address": chat}))
    turn = message_deliveries.active_turn(conn, bot_sid)
    if not turn or turn["state"] != "active":
        return _refused("not_running")
    if stopped(conn, turn):
        return _refused("stopped")
    mid = conn.exec_driver_sql(
        "SELECT room_message_id FROM agent_messages WHERE number=? AND receiver_session_id=? AND held_state='room'",
        (address.answers, chat)).scalar_one_or_none()
    row = reactions.target(conn, chat, mid) if mid else None
    if not row or row["author"] != "user":
        return _refused("not_his")
    changed = reactions.put(conn, place(conn, chat), chat, mid, message_reactions.AGENT, emoji)
    return {"ok": True, "changed": changed, "emoji": emoji, "message": mid}


def room_reaction(args, invocation) -> dict:
    from core.inbox_events import bus

    caller = caller_context_from_env(invocation.caller_env)
    emoji = known(args.emoji)
    if emoji is None:
        return _refused("eyes" if args.emoji.strip() == EYES else "unknown_emoji")
    if caller is None:
        return _refused("not_partner")
    engine = invocation.stores.session_engine
    committing = False
    try:
        with run_update_event_transaction(engine) as conn:
            reserve_write_lock(conn)
            result = _locked(conn, caller.session_id, args.ref, emoji)
            committing = True
    except Exception as exc:
        logging.getLogger(__name__).warning("Reaction failed: %s", type(exc).__name__)
        return _refused("execution_unknown" if committing else "service_unavailable")
    mid = result.pop("message", None)
    if result.get("changed"):
        try:
            with engine.connect() as conn:
                row = messages_service.get_message(conn, mid)
            if row:
                bus.publish("message.updated", row)
        except Exception:
            logging.getLogger(__name__).warning("Could not show a reaction yet", exc_info=True)
    return result
