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
    answers: int | None = None

    def target(self, conn: Connection) -> dict[str, str]:
        """Choose the existing Agent Run flag; its normal admission checks still apply."""
        from sqlalchemy import select

        from core.bots import is_valid_handle
        from storage.models import agent_sessions

        # Even an archived or inaccessible Session shadows a handle. Never
        # reroute on a refusal, or let a new Bot intercept its messages.
        if conn.scalar(select(agent_sessions.c.id).where(agent_sessions.c.id == self.name)) is not None:
            return {"session_id": self.name}
        if not is_valid_handle(self.name):
            raise AddressError("unknown_address", self.name)
        return {"bot": self.name}


class AddressError(ValueError):
    def __init__(self, code: str, name: str, suffix: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.name = name
        self.suffix = suffix


def parse_address(value: str) -> SendAddress:
    """Also used to split explicit --bot/--session-id targets without changing their kind."""
    name, slash, suffix = value.strip().partition("/")
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name) or name.isdecimal()
            or name.startswith("top_") or (slash and not suffix)):
        raise AddressError("foreign_address", value)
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
    bots = sorted(b.handle for b in list_visible_bots_in(conn)) if ctx.can_read_instance else []
    return {"ok": False, "code": "unknown_address", "bots": bots}


def send_arguments(arguments: dict) -> tuple[str, dict]:
    """Strict IPC shape before filling the shared Agent Run defaults.

    The service, not the invoking client, resolves the address under the
    caller's authority. Only the invoking client ever reads a text file.
    """
    if (arguments.keys() != {"address", "message", "queue", "no_reply"}
            or not isinstance(arguments["address"], str) or not isinstance(arguments["message"], str)
            or type(arguments["queue"]) is not bool or type(arguments["no_reply"]) is not bool):
        raise ValueError("Invalid Agent Run arguments")
    return arguments["address"], {key: arguments[key] for key in ("message", "queue", "no_reply")}
