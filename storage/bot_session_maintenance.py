"""Best-effort maintenance of existing Bot rows after service readiness."""
from __future__ import annotations

import logging
from time import monotonic

from sqlalchemy import case, func, literal, select

from storage.db import try_admitted_sqlite_writer
from storage.models import agents, agent_sessions

logger = logging.getLogger(__name__)
PASS_SECONDS = 0.25
PAGE_SIZE = 32  # The normal roster (main + eight custom Bots) fits on one page.


def _candidates(conn, deadline, after):
    # Only catalog-owned handles with an existing Session. Bad JSON isn't a Bot.
    metadata = case((func.json_valid(agents.c.metadata_json), agents.c.metadata_json), else_="{}")
    handle = func.json_extract(metadata, "$.bot.handle")
    main = agent_sessions.c.id == "ses_main"
    query = (select(agents.c.id, agent_sessions.c.id)
             .join_from(agents, agent_sessions, agent_sessions.c.id == literal("ses_").concat(handle))
             .where(agents.c.backend == "vibey", agents.c.enabled == 1, agents.c.archived_at.is_(None))
             .order_by(main.desc(), agents.c.id).limit(PAGE_SIZE))
    if after:
        agent_id, session_id = after
        query = query.where((~main | (agents.c.id > agent_id)) if session_id == "ses_main"
                            else (~main & (agents.c.id > agent_id)))
    db = conn.connection.driver_connection
    db.set_progress_handler(lambda: int(monotonic() >= deadline), 256)
    try:
        return conn.execute(query).all()
    finally:
        db.set_progress_handler(None, 0)


def _repair_one(conn, agent_id, session_id, deadline):
    from core.bots import bot_from_agent, is_valid_handle
    from core.vibe_agents import VibeAgentStore
    from storage.workbench_sessions_service import _apply_bot_session_repairs, _bot_session_repairs

    # Re-read ownership and placement after acquiring this row's zero-wait reservation.
    catalog = conn.execute(select(agents).where(agents.c.id == agent_id)).mappings().first()
    bot = bot_from_agent(VibeAgentStore._from_row(catalog)) if catalog else None
    if (bot is None or not bot.agent.enabled or bot.agent.backend != "vibey" or not is_valid_handle(bot.handle)
            or bot.session_id != session_id or bot.builtin != (bot.handle == "main")):
        return
    row = conn.execute(select(agent_sessions).where(agent_sessions.c.id == session_id)).mappings().first()
    if row is not None:
        repairs = _bot_session_repairs(conn, row, session_id=session_id, agent=catalog, workdir=str(bot.directory))
        if repairs and monotonic() < deadline:
            _apply_bot_session_repairs(conn, session_id, repairs)


def repair_existing_bot_sessions() -> None:
    """One pass, independent commits. Never bootstrap, wait for a writer, create a Bot or run git."""
    deadline = monotonic() + PASS_SECONDS
    after = None
    try:
        while monotonic() < deadline:
            with try_admitted_sqlite_writer() as conn:
                candidates = _candidates(conn, deadline, after)
            for agent_id, session_id in candidates:
                if monotonic() >= deadline:
                    return
                try:
                    with try_admitted_sqlite_writer() as conn:
                        _repair_one(conn, agent_id, session_id, deadline)
                except Exception as exc:
                    logger.warning("Bot Session maintenance skipped a row (%s)", type(exc).__name__)
            if len(candidates) < PAGE_SIZE:
                return
            after = candidates[-1]
    except Exception as exc:
        logger.warning("Bot Session maintenance skipped (%s)", type(exc).__name__)
