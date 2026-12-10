"""Resolve terminal presentation at the authenticated HTTP admission boundary."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import time
from typing import Any, TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.engine import Connection

from core.input_source import SURFACES, TERMINALS
from storage.models import remote_device_sessions

if TYPE_CHECKING:
    from vibe.authorization import AuthorizationContext


@dataclass(frozen=True)
class ResolvedInput:
    terminal: dict[str, str | bool]
    here: str | None


def resolve_input(
    conn: Connection, *, identity: Mapping[str, Any] | None,
    authorization: AuthorizationContext | None, client_hint: Any, surface_hint: Any,
) -> ResolvedInput:
    """Resolve presentation and private `here` separately from the same signed input."""
    terminal = None
    here = None
    if (isinstance(identity, Mapping) and authorization is not None
            and authorization.is_remote and authorization.subject == identity.get("sub")
            and identity.get("_device_binding") and identity.get("browser_session_id")):
        row = remote_device_sessions.c
        now = int(time.time())
        found = conn.execute(select(row.kind, row.device_id, row.cookie_exp).where(
            row.binding == identity["_device_binding"],
            row.subject == authorization.subject,
            row.session_id == identity["browser_session_id"],
            row.expires_at > now,
        )).first()
        if found is not None:
            terminal = {"iphone_app": "iphone_app", "desktop_app": "mac_app", "browser": "browser",
                        "home_screen_app": "browser"}.get(found.kind)
            if found.cookie_exp > now:
                here = found.device_id
    hint = terminal is None
    if terminal is None:
        terminal = (
            client_hint
            if isinstance(client_hint, str) and client_hint in TERMINALS and client_hint != "voice"
            else "unknown"
        )
    result: dict[str, str | bool] = {"type": terminal}
    if terminal != "unknown":
        result["surface"] = surface_hint if isinstance(surface_hint, str) and surface_hint in SURFACES else "main"
        if hint:
            result["hint"] = True
    return ResolvedInput(result, here)


def resolve_source(
    conn: Connection, *, identity: Mapping[str, Any] | None,
    authorization: AuthorizationContext | None, client_hint: Any, surface_hint: Any,
) -> dict[str, str | bool]:
    """Presentation-only callers never receive the logical device ID."""
    return resolve_input(
        conn, identity=identity, authorization=authorization,
        client_hint=client_hint, surface_hint=surface_hint,
    ).terminal
