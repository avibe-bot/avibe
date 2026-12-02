"""Controller-side access to configured ACP launch definitions. Never infer a command from an ID."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from storage.configured_assistants import configured_id, settings_rows
from storage.db import get_cached_sqlite_engine
from vibe.assistant_settings import command_arguments


# Independently bound interrupt/settlement, concurrent adapter drains and IPC.
INTERRUPT_SECONDS = 7.0
CONTROLLER_SHUTDOWN_SECONDS = 17.0
RECONCILE_SECONDS = 26.0


async def shutdown_all(controller: Any) -> None:
    # Snapshot on the controller loop, including adapters detached by a disable
    # whose interrupt/reap is still running or waiting for an idle retry.
    agents = getattr(getattr(controller, "agent_service", None), "agents", {})
    coordinator = getattr(controller, "backend_restart_coordinator", None)
    owned = {agent for key, agent in agents.items() if configured_id(key)}
    owned.update(getattr(coordinator, "retiring_configured", ()))
    results = await asyncio.gather(*(agent.shutdown_runtime() for agent in owned), return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result


def definitions(backend: str | None = None) -> list[dict[str, Any]]:
    with get_cached_sqlite_engine(read_only=True).connect() as conn:
        return settings_rows(conn, backend)


def enabled_argv(row: dict[str, Any]) -> tuple[str, ...]:
    if not configured_id(row["id"]) or not row["enabled"]:
        raise ValueError("assistant_unavailable")
    return command_arguments(row["command"])


def register_enabled(controller: Any) -> None:
    for row in definitions():
        if row["enabled"]:
            try:
                register(controller, row["id"], enabled_argv(row))
            except ValueError:
                # Isolate one unusable definition without logging its command.
                logging.getLogger(__name__).warning("Invalid configured backend definition: %s", row["id"])


def register(controller: Any, backend: str, argv: tuple[str, ...]) -> None:
    from modules.agents.acp.agent import ConfiguredAcpAgent

    controller.agent_service.register(ConfiguredAcpAgent(controller, backend_id=backend, argv=argv))
