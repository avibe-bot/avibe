"""Owner process gates and the Owner-approved bearer-only local adapter policy."""

from __future__ import annotations

import asyncio
import ipaddress

from core import surface_v1 as wire
from vibe import local_caller as callers

CONTROL_AUTH_SCOPE_KEY = "avibe_surface_control_authenticated"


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
            caller = await asyncio.to_thread(callers.local_caller, *_endpoints(connection), require_identity=True)
        if not isinstance(caller, callers.Caller) or caller.agent:
            raise wire.SurfaceError("surface_unauthorized", 403)
    except (callers.CallerGone, OSError):
        raise wire.SurfaceError("surface_unauthorized", 403) from None


class SurfacePeerPolicy:
    """Local adapters use bearer authority, without process classification.

    Real endpoints remain available for a future Owner-opt-in executable policy.
    Controller ingress requires the relay's existing control IPC authentication,
    then the route separately authenticates the adapter's Surface bearer.
    """

    def admit_loopback(self, client: tuple, server: tuple) -> None:
        return None

    def admit_controller(self, connection) -> None:
        if connection.scope.get(CONTROL_AUTH_SCOPE_KEY) is not True:
            raise wire.SurfaceError("surface_unauthorized", 403)


POLICY = SurfacePeerPolicy()


async def require_loopback_peer(connection) -> None:
    client, server = _endpoints(connection)
    try:
        await asyncio.to_thread(POLICY.admit_loopback, client, server)
    except (callers.CallerGone, OSError):
        raise wire.SurfaceError("surface_unauthorized", 403) from None


async def require_controller_peer(connection) -> None:
    await asyncio.to_thread(POLICY.admit_controller, connection)
