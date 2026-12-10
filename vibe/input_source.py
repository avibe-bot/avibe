"""Resolve terminal presentation at the authenticated HTTP admission boundary."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import logging
import time
from typing import Any, TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.engine import Connection
from sqlalchemy.sql.elements import ColumnElement

from core.input_source import SURFACES, TERMINALS
from storage.device_registry import binding_retired
from storage.models import remote_device_sessions, state_meta
from storage.remote_access_authorization_service import REVOKED_BROWSER_SESSION_KEY_PREFIX

if TYPE_CHECKING:
    from vibe.authorization import AuthorizationContext

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ResolvedInput:
    terminal: dict[str, str | bool]
    here: str | None


def _lookup_here(
    conn: Connection, scope: tuple[ColumnElement[bool], ...], *, binding: str, sid: str, now: int,
) -> str | None:
    row = remote_device_sessions.c
    found = conn.execute(select(row.device_id, row.cookie_exp).where(*scope)).first()
    if found is None or found.cookie_exp is None or found.cookie_exp <= now:
        return None
    revoked = select(state_meta.c.key).where(
        state_meta.c.key == REVOKED_BROWSER_SESSION_KEY_PREFIX + sid,
    ).exists()
    if binding_retired(conn, binding) or conn.scalar(select(revoked)):
        return None
    return found.device_id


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
        binding, sid = identity["_device_binding"], identity["browser_session_id"]
        scope = (
            row.binding == binding,
            row.subject == authorization.subject,
            row.session_id == sid,
            row.expires_at > now,
        )
        kind = conn.scalar(select(row.kind).where(*scope))
        terminal = {"iphone_app": "iphone_app", "desktop_app": "mac_app", "browser": "browser",
                    "home_screen_app": "browser"}.get(kind)
        # The label above keeps its released semantics. Private device
        # provenance is optional and must not abort the enclosing reservation.
        try:
            with conn.begin_nested():
                device = _lookup_here(conn, scope, binding=binding, sid=sid, now=now)
        except Exception as error:
            # Do not log SQL parameters or signed input identity.
            logger.warning("Device input origin lookup unavailable (%s)", type(error).__name__)
        else:
            here = device
    hint = terminal is None
    if terminal is None:
        terminal = client_hint if isinstance(client_hint, str) and client_hint in TERMINALS else "unknown"
    result: dict[str, str | bool] = {"type": terminal}
    if terminal != "unknown":
        result["surface"] = surface_hint if isinstance(surface_hint, str) and surface_hint in SURFACES else "main"
        if hint:
            result["hint"] = True
    return ResolvedInput(result, here)
