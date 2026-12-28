"""Surface process gates. Adapter permission remains an explicit Owner decision."""

from __future__ import annotations

import asyncio
import ipaddress

from core import surface_v1 as wire
from vibe import local_caller as callers


def _endpoints(connection) -> tuple[tuple, tuple]:
    ends = connection.scope.get("client"), connection.scope.get("server")
    try:
        for end in ends:
            if not isinstance(end, (tuple, list)) or len(end) < 2 or not ipaddress.ip_address(end[0]).is_loopback:
                raise ValueError
            if type(end[1]) is not int or not 0 < end[1] < 65536:
                raise ValueError
    except (TypeError, ValueError):
        raise wire.SurfaceError("surface_unauthorized", 403) from None
    return ends


async def require_owner(connection) -> None:
    """Controller-owned management gate, before reading any body or mutating."""
    try:
        trusted = connection.scope.get("state", {}).get("avibe_local_caller")
        if trusted is not None:
            caller = await asyncio.to_thread(trusted)
        else:
            caller = await asyncio.to_thread(callers.local_caller, *_endpoints(connection))
        if not isinstance(caller, callers.Caller) or caller.agent:
            raise wire.SurfaceError("surface_unauthorized", 403)
    except (callers.CallerGone, OSError):
        raise wire.SurfaceError("surface_unauthorized", 403) from None


class SurfacePeerPolicy:
    """One owner for the pending A/B choice, with no production allow path.

    A can resolve executable/script identity using the original endpoints.
    B can evaluate caller.agent. A relay must eventually present a trusted
    Controller-issued decision; its own process identity is never the adapter.
    """

    def admit_loopback(self, caller: callers.Caller, client: tuple, server: tuple) -> None:
        raise wire.SurfaceError("surface_unauthorized", 403)

    def admit_controller(self, connection) -> None:
        raise wire.SurfaceError("surface_unauthorized", 403)


POLICY = SurfacePeerPolicy()


async def require_loopback_peer(connection) -> None:
    client, server = _endpoints(connection)
    try:
        caller = await asyncio.to_thread(callers.local_caller, client, server)
        if not isinstance(caller, callers.Caller):
            raise wire.SurfaceError("surface_unauthorized", 403)
        await asyncio.to_thread(POLICY.admit_loopback, caller, client, server)
    except (callers.CallerGone, OSError):
        raise wire.SurfaceError("surface_unauthorized", 403) from None


async def require_controller_peer(connection) -> None:
    await asyncio.to_thread(POLICY.admit_controller, connection)
