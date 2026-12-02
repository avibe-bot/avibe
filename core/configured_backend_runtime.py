"""Controller-side access to configured ACP launch definitions. Never infer a command from an ID."""
from __future__ import annotations

import logging
from typing import Any

from storage.configured_assistants import configured_id, settings_rows
from storage.db import get_cached_sqlite_engine
from vibe.assistant_settings import command_arguments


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
