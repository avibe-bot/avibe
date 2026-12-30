"""Controller side of the restore-points API. No dispatch, settlement or provider calls."""
from __future__ import annotations

import asyncio
from datetime import datetime
import logging

from sqlalchemy import select

from config import paths
from core.agent_session_context import session_model_settings
from core.agent_core.harness.context import messages_tokens
from core.agent_core.harness.projection import context_view
from core.agent_core.tools.paths import run_to_end
from storage import messages_service, restore_points as store, rooms, topic_list_setting
from storage.agent_session_rows import session_route_settings, session_speed
from storage.context_return import topics_said_in
from storage.context_versions import PointError, capture, decode, display_ids
from storage.context_visibility import words_of_an_edit
from storage.models import agents

logger = logging.getLogger(__name__)

# Release floor: see docs/plans/vibey-restore-points.md. No setting, request
# or environment override. Reads must honor existing returns in either build.
RESTORE_POINT_RETURN_ENABLED = True


def _estimate(conn, sid: str, tokens: int, *, context_tokens: int | None = None) -> float | None:
    from core.vibe_agents import normalize_agent_name
    from core.handlers.model_hub.pricing import context_tier_price, context_tier_size, load_price_table
    from vibe import models_dev_catalog

    settings = session_route_settings(conn, sid)
    inherited = None
    if not settings["model"]:
        if settings["agent_id"]:
            inherited = conn.scalar(select(agents.c.model).where(agents.c.id == settings["agent_id"]))
        elif (name := (settings["agent_name"] or "").strip()):
            inherited = conn.scalar(select(agents.c.model).where(agents.c.normalized_name == normalize_agent_name(name)))
    model, _, _ = session_model_settings(settings, fallback_model=inherited)
    if not model:
        return None
    # Read local rates only. The default loader can schedule a network refresh.
    prices = load_price_table(paths.get_state_dir(), catalog_loader=lambda: (
        models_dev_catalog.cached_models_dev_catalog(projected=True), None, False,
    ))
    price = prices.price(model)
    if price is None:
        return None
    if session_speed(settings["metadata"]) == "fast" and price.fast:
        price = price.fast
    rate = context_tier_price(price, context_tier_size(price, context_tokens if context_tokens is not None else tokens))
    cached = rate.cache_read if "cache_read" in rate.listed_cache_rates else 0
    return max(0, rate.input - cached) * tokens / 1_000_000


def return_available(session) -> bool:
    """Advertise only writable Vibey targets after the Owner and Experimental checks."""
    return RESTORE_POINT_RETURN_ENABLED and session["agent_backend"] == "vibey" and session["status"] == "active"


def _read(conn, sid, point_id, busy):
    session = store.target(conn, sid)
    rows = store.points(conn, sid)
    target = next((row for row in rows if row["id"] == point_id), None)
    if point_id and not target:
        raise PointError("not_found")
    current = None
    if rows and not busy:
        try:
            current = capture(conn, sid)
        except PointError as error:
            busy = str(error) == "busy"
        except Exception as error:
            # A damaged live tail must not hide earlier, healthy points. The
            # selected version is verified separately; writes still fail closed.
            logger.warning("Live context comparison unavailable: %s", type(error).__name__)
    for row in rows:
        row["current"] = bool(current and current.matches(row["version_id"]))
    result = {"present_is_point": any(row["current"] for row in rows), "busy_reason": "busy" if busy else None}
    if not target:
        # target() already checked Experimental. Retained Sessions can open
        # the panel after enabling it without fetching a fresh bootstrap.
        if return_available(session):
            result["return_available"] = True
        return {**result, "points": rows}
    version_id = target["version_id"]
    body = conn.exec_driver_sql("SELECT body FROM context_versions WHERE id=?", (version_id,)).scalar_one()
    document, entries = decode(version_id, body)
    tokens = messages_tokens(context_view(entries).messages)
    # What was said in a topic stays there. The page says beside the count that the partner forgets it.
    # Quiet bot-profile / topic lifecycle markers are factual timeline lines, not rolled-back dialogue.
    disappearing = {
        mid for mid in display_ids(conn, sid)
        if not mid.startswith(rooms.TOPIC_INPUT) and not mid.startswith(messages_service.BOT_PROFILE_ID_PREFIX)
    }.difference(set(document["display"]) - words_of_an_edit(document, sid, conn.exec_driver_sql)[0])
    topics = topic_list_setting.enabled(conn) and rooms.topics_of(conn, sid)
    try:
        estimate = _estimate(conn, sid, tokens)
    except Exception:
        logger.warning("Restore point price unavailable")
        estimate = None
    return {**result, "messages_removed": len(disappearing),
            "topics_forgotten": len(topics_said_in(conn, sid, target["created_at"])) if topics else None, "tokens": tokens, "cost_usd": estimate}


def _operate(engine, sid, action, point_id, label, busy):
    if action in {"list", "preview-return", "create"}:
        with engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            if action != "create":
                return _read(conn, sid, point_id, busy)
            store.target(conn, sid, writable=True)
            version = capture(conn, sid)
    with engine.begin() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        if action == "create":
            point_id = store.save(conn, sid, version, kind="manual", label=label)
        else:
            store.target(conn, sid, writable=True)
            if action == "rename":
                store.rename(conn, sid, point_id, label)
            else:
                store.remove(conn, sid, point_id)
    return {"point_id": point_id}


async def _dispatch(manager, sid, action, payload, language):
    if action == "return" and not RESTORE_POINT_RETURN_ENABLED:
        raise PointError("feature_off")
    engine = manager._sqlite_engine()

    def authorize_target():
        with engine.connect() as conn:
            store.target(conn, sid, writable=action not in {"list", "preview-return"})

    await manager._run_off_loop(authorize_target)
    fields = {"create": {"label"}, "list": set(), "preview-return": {"point_id"},
              "return": {"point_id", "save_present"}, "delete": {"point_id"}, "rename": {"point_id", "label"}}
    if action not in fields or not isinstance(payload, dict) or set(payload) - fields[action]:
        raise PointError("invalid_payload")
    pid = payload.get("point_id")
    if "point_id" in fields[action] and (not isinstance(pid, str) or not pid):
        raise PointError("invalid_payload")
    if action == "return":
        if type(payload.get("save_present")) is not bool:
            raise PointError("invalid_payload")
        return await _return_to_point(manager, sid, pid, save_present=payload["save_present"], language=language)
    label = payload.get("label")
    if action == "create" and (label is None or label == ""):
        label = None  # structured default: kind + created_at, in the reader's locale
    elif "label" in fields[action]:
        label = store.checked_label(label)
    service = getattr(manager.controller, "agent_service", None)
    adapter = service.agents.get("vibey") if service else None
    if action != "create":
        runtime = adapter._runtimes.get(sid) if adapter else None
        busy = sid in manager.in_flight or sid in manager._resetting_conversations or bool(runtime and runtime.lock.locked())
        return await manager._run_off_loop(lambda: _operate(engine, sid, action, pid, label, busy))

    return await _fenced(manager, adapter, sid, lambda: _operate(engine, sid, action, pid, label, False))


async def _return_to_point(manager, sid, point_id, *, save_present, language="en"):
    """Called only after the release gate and owner and target checks."""
    from core import seen
    from core.inbox_events import bus
    from storage.context_return import switch

    engine = manager._sqlite_engine()
    service = getattr(manager.controller, "agent_service", None)
    adapter = service.agents.get("vibey") if service else None

    def notice(conn, point_at):  # The page draws it again, in the reader's language and clock.
        from core.agent_input import format_harness_time
        from core.bots import bot_display_name, list_bots_in
        from vibe.i18n import t

        name = next((bot_display_name(bot.agent, language) or bot.handle for bot in list_bots_in(conn) if bot.session_id == sid), "")
        at = format_harness_time(datetime.fromisoformat(point_at.replace("Z", "+00:00")).astimezone(), compact=True)
        return t("contextReturned.topic", language, name=name, time=at)

    result = await _fenced(
        manager, adapter, sid, lambda: switch(engine, sid, point_id, save_present=save_present, notice=notice), returning=True)
    for event in result.pop("topic_events"):
        bus.publish(*event)
    await asyncio.to_thread(seen.turn_over, engine, sid)
    return result


async def _fenced(manager, adapter, sid, operation, *, returning=False):
    from core.agent_core.ai import message_threads, responses_native

    async def commit():
        result = await manager._run_off_loop(operation)
        if returning:
            message_threads.claims.pop(sid, None)
            message_threads.parents.pop(sid, None)
            responses_native.forget(sid)
            adapter.store.forget(sid)
            try:
                note = getattr(manager.controller, "note_session_tokens", None)
                if note is not None:
                    note(manager._delivery_context(sid), total=0)
            except Exception:
                logger.warning("Could not clear the Session occupancy footer")
        return result

    if not adapter:
        raise PointError("unavailable")
    if sid in manager._resetting_conversations or sid in manager._conversation_reset_receipts:
        raise PointError("busy")
    # Same admission fence as a Bot reset, but never stop, join or settle a Turn.
    manager._resetting_conversations.add(sid)
    manager._point_writers[sid] = asyncio.Event()
    try:
        join_admission = getattr(manager, "_join_session_delivery_admission", None)
        if callable(join_admission):
            await join_admission(sid)
        if sid in manager.in_flight or manager._pending_terminal_for_session(sid):
            raise PointError("busy")
        has_durable_active = getattr(manager, "_has_active_durable_turn_async", None)
        if callable(has_durable_active) and await has_durable_active(sid):
            raise PointError("busy")
        async with adapter._held(sid, wait=False) as runtime:
            if runtime is None:
                raise PointError("busy")
            return await run_to_end(commit())  # even repeated HTTP cancellation cannot release admission mid-write
    finally:
        manager._resetting_conversations.remove(sid)
        manager._point_writers.pop(sid).set()
        if sid not in manager.in_flight:
            try:
                await run_to_end(manager._resume_post_terminal(sid))
            except Exception:
                logger.warning("Could not resume queue after a restore point operation")


async def handle(manager, data: dict) -> dict:
    from core.handlers.request_preview import require_preview_owner
    from vibe.authorization import InstanceAuthorizationError

    try:
        await asyncio.to_thread(require_preview_owner, data.get("caller"))
        result = await _dispatch(manager, data["session_id"], data["action"], data["payload"], data["language"])
        return {"ok": True, **result}
    except InstanceAuthorizationError:
        return {"ok": False, "code": "not_owner"}
    except PointError as error:
        return {"ok": False, "code": str(error)}
    except Exception as error:
        logger.warning("Restore points unavailable: %s", type(error).__name__)
        return {"ok": False, "code": "unavailable"}
