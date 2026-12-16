"""Backfill Vibe session titles from backend-native session metadata."""

from __future__ import annotations

from contextlib import contextmanager
import importlib
import logging
from pathlib import Path
import sys
from typing import Any, Iterator

from sqlalchemy import Engine

from config import paths
from core.inbox_events import bus
from core.services import sessions as workbench_sessions_service
from modules.agents.catalog import NATIVE_CLI_BACKENDS
from modules.agents.native_sessions.base import derive_first_prompt_title
from modules.agents.native_sessions.providers import DEFAULT_PROVIDER_SPECS
from modules.agents.native_sessions.service import AgentNativeSessionService
from storage import messages_service
from storage.db import (
    create_sqlite_engine,
    get_cached_sqlite_engine,
    is_migration_lock_held_by_current_thread,
)

logger = logging.getLogger(__name__)


@contextmanager
def _session_titles_engine(db_path: Path | None = None) -> Iterator[Engine]:
    """Reuse the process-local pooled engine unless this thread holds the migration lock."""
    owns_engine = is_migration_lock_held_by_current_thread(db_path)
    engine = (
        create_sqlite_engine(db_path, synchronous_full=True)
        if owns_engine
        else get_cached_sqlite_engine(db_path)
    )
    try:
        yield engine
    finally:
        if owns_engine:
            engine.dispose()


def _publish_backfilled_session_title(
    updated: dict[str, Any],
    inbox_row: dict[str, Any] | None,
) -> None:
    bus.publish(
        "session.activity",
        {
            "session_id": updated["id"],
            "scope_id": updated.get("scope_id"),
            "event": "updated",
            "title": updated.get("title"),
        },
    )
    if inbox_row is not None:
        bus.publish("inbox.session.updated", inbox_row)


def persist_and_publish_session_title(
    *,
    agent_session_id: str,
    backend: str,
    native_session_id: str,
    title: str,
    source: str = "backend",
    confidence: str | None = "high",
    db_path: Path | None = None,
) -> dict[str, Any] | None:
    """Persist a known backend session title and publish realtime updates.

    Best-effort and write-once: returns the updated session payload when a title
    was written, otherwise ``None``. Returns ``None`` without creating a SQLite
    file when the state database does not exist yet.
    """

    if not (agent_session_id and backend and native_session_id and str(title or "").strip()):
        return None

    path = db_path or paths.get_sqlite_state_path()
    if not path.is_file():
        return None

    inbox_row: dict[str, Any] | None = None
    with _session_titles_engine(path) as engine:
        with engine.begin() as conn:
            updated = workbench_sessions_service.backfill_session_title(
                conn,
                agent_session_id,
                title=title,
                backend=backend,
                source=source,
                confidence=confidence,
                native_session_id=native_session_id,
            )
            if updated is not None:
                try:
                    inbox_row = messages_service.get_inbox_session(conn, agent_session_id, platform="avibe")
                except Exception:
                    logger.debug("session-title: failed to build inbox row", exc_info=True)

    if updated is None:
        return None
    _publish_backfilled_session_title(updated, inbox_row)
    return updated


def preload_backfill_imports(backend: str | None = None) -> None:
    """Warm lazy title-backfill provider modules on the caller thread before worker offload.

    First-time imports register loggers in ``logging.root.manager.loggerDict``.
    Loading them on the event loop thread before scheduling a background worker
    prevents concurrent dictionary mutation while teardown log capture iterates
    ``loggerDict``.
    """
    if backend and backend in NATIVE_CLI_BACKENDS:
        for spec in DEFAULT_PROVIDER_SPECS:
            if spec.module_path in sys.modules:
                continue
            try:
                importlib.import_module(spec.module_path)
            except Exception:
                logger.debug(
                    "session-title: failed to preload %s provider module",
                    spec.agent_name,
                    exc_info=True,
                )


def backfill_agent_session_title(
    *,
    agent_session_id: str,
    backend: str,
    native_session_id: str,
    working_path: str,
    fallback_first_user_message: str = "",
    db_path: Path | None = None,
) -> dict[str, Any] | None:
    """Backfill one empty ``agent_sessions.title`` from backend metadata.

    Best-effort and write-once: returns the updated session payload when a title
    was written, otherwise ``None``. User-owned or already non-empty titles are
    preserved by the storage-layer writer. Returns ``None`` without creating a
    SQLite file when the state database does not exist yet.
    """

    if not (agent_session_id and backend and native_session_id and working_path):
        return None

    path = db_path or paths.get_sqlite_state_path()
    if not path.is_file():
        return None

    inbox_row: dict[str, Any] | None = None
    updated: dict[str, Any] | None = None
    with _session_titles_engine(path) as engine:
        with engine.connect() as conn:
            try:
                first_user_message = messages_service.first_user_text(conn, agent_session_id)
            except Exception:
                logger.debug("session-title: failed to read first user text", exc_info=True)
                first_user_message = ""
        if backend in NATIVE_CLI_BACKENDS:
            candidate = AgentNativeSessionService().get_title(
                working_path=working_path,
                agent=backend,
                native_session_id=native_session_id,
                first_user_message=first_user_message or fallback_first_user_message,
            )
        else:
            # A backend with no native session store (the Avibe Agent) is titled the way
            # the native providers title a session without metadata: from its first prompt.
            candidate = derive_first_prompt_title(first_user_message or fallback_first_user_message)
        if candidate is None:
            return None
        with engine.begin() as conn:
            updated = workbench_sessions_service.backfill_session_title(
                conn,
                agent_session_id,
                title=candidate.title,
                backend=backend,
                source=candidate.source,
                confidence=candidate.confidence,
                native_session_id=native_session_id,
            )
            if updated is not None:
                try:
                    inbox_row = messages_service.get_inbox_session(conn, agent_session_id, platform="avibe")
                except Exception:
                    logger.debug("session-title: failed to build inbox row", exc_info=True)

    if updated is None:
        return None
    _publish_backfilled_session_title(updated, inbox_row)
    return updated
