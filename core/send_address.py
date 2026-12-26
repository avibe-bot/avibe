"""Local message addresses. A reply number annotates a target, never selects it."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection


@dataclass(frozen=True)
class SendAddress:
    name: str
    answers: int | str | None = None

    def target(self, conn: Connection) -> dict[str, str]:
        """Choose the existing Agent Run flag; its normal admission checks still apply."""
        from sqlalchemy import select

        from core.bots import is_valid_handle
        from storage.agent_session_rows import is_partner_topic
        from storage.models import agent_sessions

        if is_partner_topic(self.name):
            raise AddressError("unknown_address", self.name)

        # Even an archived or inaccessible Session shadows a handle. Never
        # reroute on a refusal, or let a new Bot intercept its messages.
        if conn.scalar(select(agent_sessions.c.id).where(agent_sessions.c.id == self.name)) is not None:
            return {"session_id": self.name}
        if not is_valid_handle(self.name):
            raise AddressError("unknown_address", self.name)
        return {"bot": self.name}


class SendConfirmationLost(RuntimeError):
    """A direct send committed but its reply could not be projected."""


class AddressError(ValueError):
    def __init__(self, code: str, name: str, suffix: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.name = name
        self.suffix = suffix


def parse_address(value: str) -> SendAddress:
    """Also used to split explicit --bot/--session-id targets without changing their kind."""
    name, slash, suffix = value.strip().partition("/")
    if "::" in name or name.startswith("top_") or re.fullmatch(r"[^@\s]+@[^@\s]+", name):
        raise AddressError("foreign_address", value)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name) or name.isdecimal() or (slash and not suffix):
        raise AddressError("unknown_address", value)
    if not slash:
        return SendAddress(name)
    if not re.fullmatch(r"[1-9][0-9]{0,18}", suffix) or int(suffix) >= 2**63:
        raise AddressError("wrong_answer", name, suffix)
    return SendAddress(name, int(suffix))


def unknown_address(conn: Connection, *, authorization_context=None) -> dict:
    """Same refusal for a missing or inaccessible target. Only expose public roster handles."""
    from core.bots import list_visible_bots_in
    from vibe.authorization import default_authorization_context

    ctx = default_authorization_context() if authorization_context is None else authorization_context
    bots = sorted(b.handle for b in list_visible_bots_in(conn)) if ctx.is_instance_owner else []
    return {"ok": False, "code": "unknown_address", "bots": bots}


def resolve_run_address(args) -> SendAddress | None:
    """Called in the admission worker. Legacy explicit targets keep their kind."""
    from storage.db import get_cached_sqlite_engine

    if hasattr(args, "send_address"):
        from core.bots import bot_session_id
        from storage.agent_session_rows import visible_bot_session_agent_id
        from storage.project_access_service import can_chat_session
        from vibe.authorization import default_authorization_context, require_instance_role

        address = parse_address(args.send_address)
        ctx = default_authorization_context()
        with get_cached_sqlite_engine(read_only=True).connect() as conn:
            target = address.target(conn)
            if not ctx.is_instance_owner:
                sid = target.get("session_id") or bot_session_id(address.name)
                if visible_bot_session_agent_id(conn, sid):
                    require_instance_role(ctx, "owner")
                if "bot" in target or not can_chat_session(conn, ctx, sid):
                    raise AddressError("unknown_address", address.name)
        vars(args).update(target)
        return address
    for key in ("bot", "session_id"):
        value = (getattr(args, key, None) or "").strip()
        if re.fullmatch(r"[^/]+/[0-9]+", value):
            name, suffix = value.split("/")
            if not re.fullmatch(r"[1-9][0-9]{0,18}", suffix) or int(suffix) >= 2**63:
                raise AddressError("wrong_answer", name, suffix)
            setattr(args, key, name)
            return SendAddress(name, int(suffix))
    return None


def sender_address(conn: Connection, session_id: str) -> str:
    """Use a handle only when replying to it would reach this very Session."""
    from core.bots import bot_handle_for_session_id
    from storage.agent_session_rows import visible_bot_session_agent_id

    handle = bot_handle_for_session_id(session_id)
    if handle and visible_bot_session_agent_id(conn, session_id) and "bot" in SendAddress(handle).target(conn):
        return handle
    return session_id


def send_arguments(arguments: dict) -> tuple[str, dict]:
    """Strict IPC shape before filling the shared Agent Run defaults.

    The service, not the invoking client, resolves the address under the
    caller's authority. Only the invoking client ever reads a text file.
    """
    if 'later' in arguments:
        if arguments['later'] is not True or 'queue' in arguments:
            raise ValueError('Invalid Agent Run arguments')
        arguments = {k: v for k, v in arguments.items() if k != 'later'} | {'queue': False}
    if arguments.get('reopen') is True and 'speech_call' in arguments:
        arguments = {k: v for k, v in arguments.items() if k != 'reopen'}
    if 'speech_call' in arguments or 'operation_key' in arguments:
        key, call = arguments.get('operation_key'), arguments.get('speech_call')
        if (not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32}", key)
                or not isinstance(call, str) or not 0 < len(call) <= 8192):
            raise ValueError("Invalid Agent Run arguments")
        arguments = {k: v for k, v in arguments.items() if k not in ('operation_key', 'speech_call')}
    if (arguments.keys() != {"address", "message", "queue", "no_reply"}
            or not isinstance(arguments["address"], str) or not isinstance(arguments["message"], str)
            or type(arguments["queue"]) is not bool or type(arguments["no_reply"]) is not bool):
        raise ValueError("Invalid Agent Run arguments")
    return arguments["address"], {key: arguments[key] for key in ("message", "queue", "no_reply")}


def room_address(value: str, handle: str) -> SendAddress | None:
    """Only a partner's own handle or the reserved topic namespace can mean speech."""
    from storage.agent_session_rows import is_partner_topic

    name, slash, suffix = value.strip().partition('/')
    if name != handle and not is_partner_topic(name):
        return None
    if slash and re.fullmatch(r'(?:r?msg_)[a-zA-Z0-9_-]+', suffix):
        return SendAddress(name, suffix)
    return parse_address(value)
