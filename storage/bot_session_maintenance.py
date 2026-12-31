"""Best-effort maintenance of existing Bot rows after service readiness."""
from __future__ import annotations

import logging
from threading import Event
from time import monotonic

from sqlalchemy import case, func, literal, select
from sqlalchemy.exc import SQLAlchemyError

from core.bots import bot_from_agent, is_valid_handle
from storage.agent_session_rows import _bot_session_id_column, bot_handle_for_session
from core.inbox_events import publish_bots_changed
from core.vibe_agents import VibeAgentStore, _clean_optional, is_builtin_default_agent
from storage.agent_session_rows import SYSTEM_BOT_HANDLES, decode_metadata_object
from storage.bot_session_paths import BotSessionHome
from storage.db import _is_sqlite_busy, get_cached_sqlite_engine, try_admitted_sqlite_writer
from storage.models import agents, agent_sessions
from storage.session_reclaim import explicit_override_names
from storage.workbench_sessions_service import (
    MAIN_SESSION_ID, _apply_bot_session_repairs, _bot_session_repairs, sync_bot_route,
)
from vibe.runtime import current_process_owns_service_instance

logger = logging.getLogger(__name__)
PASS_SECONDS = 0.25
RETRY_SECONDS = 120
PAGE_SIZE = 32  # The normal roster (main + eight custom Bots) fits on one page.


def _candidates(conn, after):
    metadata = case((func.json_valid(agents.c.metadata_json), agents.c.metadata_json), else_="{}")
    handle = func.json_extract(metadata, "$.bot.handle")
    main = agent_sessions.c.id == MAIN_SESSION_ID
    query = (select(agents.c.id, agent_sessions.c.id)
             .join_from(agents, agent_sessions, agent_sessions.c.id == _bot_session_id_column())
             .where(handle.is_not(None), agents.c.backend == "vibey", agents.c.enabled == 1, agents.c.archived_at.is_(None))
             .order_by(main.desc(), agents.c.id).limit(PAGE_SIZE))
    if after:
        agent_id, session_id = after
        query = query.where((~main | (agents.c.id > agent_id)) if session_id == MAIN_SESSION_ID
                            else (~main & (agents.c.id > agent_id)))
    return conn.execute(query).all()


def _repairs(conn, agent_id, session_id, location):
    """Two indexed reads, then only in-memory checks. No path resolution or imports."""
    row = conn.execute(select(agent_sessions).where(agent_sessions.c.id == session_id)).mappings().first()
    if row is None:
        return {}
    ids = {agent_id}
    if session_id == MAIN_SESSION_ID and row["agent_id"] != agent_id:
        ids.add(row["agent_id"])  # The legacy transition must also prove its old catalog identity.
    catalog = {r["id"]: VibeAgentStore._from_row(r) for r in
               conn.execute(select(agents).where(agents.c.id.in_(ids))).mappings()}
    agent = catalog.get(agent_id)
    bot = bot_from_agent(agent) if agent is not None else None
    if (bot is None or not agent.enabled or agent.backend != "vibey" or bot.handle != location.handle
            or bot.session_id != session_id or bot.builtin != (session_id == MAIN_SESSION_ID)):
        return {}
    old = catalog.get(row["agent_id"])
    repairs = _bot_session_repairs(row, session_id=session_id, agent={"id": agent.id, "name": agent.name},
                                   workdir=bot.session_workdir if bot.from_chat else location.workdir, location=location,
                                   legacy_builtin=bool(old and old.backend == "vibey" and is_builtin_default_agent(old)))
    pins = explicit_override_names(decode_metadata_object(row["metadata_json"]))
    if ((row["model"], row["reasoning_effort"]) != (agent.model, agent.reasoning_effort)
            or any(value != _clean_optional(value) for value in (agent.model, agent.reasoning_effort))
            or "model" in pins or (row["model"] and not row["reasoning_effort"] and "reasoning_effort" not in pins)):
        repairs["route"] = True
    return repairs


def _expired(cancel, deadline):
    return cancel.is_set() or monotonic() >= deadline


def _stop(cancel, deadline):
    # Ownership checks stat the service lock. Never call this inside a writer reservation.
    return _expired(cancel, deadline) or not current_process_owns_service_instance()


def _screen_page(engine, home, after, cancel, deadline):
    pending = []
    with engine.connect() as conn:
        if _stop(cancel, deadline):  # Factory/pool/SQLite waits on the daemon count against its budget.
            return [], pending
        db = conn.connection.driver_connection
        db.set_progress_handler(lambda: int(_expired(cancel, deadline)), 256)
        try:
            candidates = _candidates(conn, after)
            for agent_id, session_id in candidates:
                if _stop(cancel, deadline):
                    break
                handle = bot_handle_for_session(conn, session_id)
                if not is_valid_handle(handle) or handle in SYSTEM_BOT_HANDLES:
                    continue
                try:
                    location = home.location(handle)  # lstat only the present Bot directory, before any writer.
                    if _repairs(conn, agent_id, session_id, location):
                        pending.append((agent_id, session_id, location))
                except SQLAlchemyError:
                    raise  # Opening or reading failed; end the pass, not one warning per Bot.
                except Exception as exc:
                    logger.warning("Bot Session maintenance skipped a row (%s)", type(exc).__name__)
            return candidates, pending
        finally:
            db.set_progress_handler(None, 0)  # This connection returns to the shared reader pool.


def _repair_one(agent_id, session_id, location, cancel, deadline):
    changed = False
    with try_admitted_sqlite_writer() as conn:
        if _expired(cancel, deadline):
            raise TimeoutError
        repairs = _repairs(conn, agent_id, session_id, location)
        if repairs:
            if _expired(cancel, deadline):
                raise TimeoutError
            repairs.pop("route", None)
            if repairs:
                _apply_bot_session_repairs(conn, session_id, repairs)
            changed = sync_bot_route(conn, session_id, agent_id=agent_id)
    if changed:
        publish_bots_changed(location.handle)
    return changed


def repair_existing_bot_sessions(cancel: Event) -> None:
    """Screen once off-loop. Only a single zero-wait writer spends the short budget."""
    until = monotonic() + RETRY_SECONDS
    after = None
    aligned = 0
    pending = {}
    screened = False
    try:
        if _stop(cancel, until):
            return
        engine = get_cached_sqlite_engine(read_only=True)
        while not _stop(cancel, until):
            home = BotSessionHome.capture()
            while not screened and not _stop(cancel, until):
                try:
                    candidates, page = _screen_page(engine, home, after, cancel, until)
                except SQLAlchemyError as exc:
                    if not _is_sqlite_busy(exc):
                        raise
                    break  # Retry only this page, not the preceding ones.
                pending.update({(aid, sid): location.handle for aid, sid, location in page})
                if _stop(cancel, until):
                    return
                screened = len(candidates) < PAGE_SIZE
                if not screened:
                    after = candidates[-1]
            for agent_id, session_id in list(pending):
                if _stop(cancel, until):
                    return
                try:
                    location = home.location(pending[agent_id, session_id])
                    if _repair_one(agent_id, session_id, location, cancel, min(until, monotonic() + PASS_SECONDS)):
                        aligned += 1
                except Exception as exc:
                    if isinstance(exc, TimeoutError) or _is_sqlite_busy(exc):
                        continue
                    logger.warning("Bot Session maintenance skipped a row (%s)", type(exc).__name__)
                del pending[agent_id, session_id]
            if (screened and not pending) or _stop(cancel, until) or cancel.wait(min(1, until - monotonic())):
                return
    except Exception as exc:
        logger.warning("Bot Session maintenance skipped (%s)", type(exc).__name__)
    finally:
        logger.info("Bot Session maintenance aligned=%d left=%s", aligned, len(pending) if screened else "unknown")
