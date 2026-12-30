"""Vibe Agents and Bots HTTP routes extracted from ``vibe.ui_server``."""

from __future__ import annotations

import asyncio

from fastapi import Request as FastAPIRequest

from vibe.i18n import t
from vibe.ui_compat import g, jsonify, request


def _ui_server():
    from vibe import ui_server

    return ui_server


def _vibe_agent_result_response(result: dict):
    status = 200
    if not result.get("ok", True):
        code = result.get("code")
        if code in {"agent_in_use", "agent_archived_read_only", "agent_is_bot"}:
            status = 409
        elif code in {"agent_not_found", "agent_import_source_not_found"}:
            status = 404
        else:
            status = 400
    return jsonify(result), status


# Vibe Agent CRUD lives under /api/agents/* — same /api/* convention as
# every other V2 endpoint (/api/sessions, /api/projects, /api/harness/*,
# /api/inbox, ...). The earlier /agents URL collided with the React SPA
# route at the same path; moving the API to /api/agents/* is the root-
# cause fix and removes the Accept-sniffing hack that lived here.
def vibe_agents_get():
    from vibe import api

    try:
        user_context = getattr(g, "authorization_context", None)
        include_disabled = str(request.args.get("include_disabled") or request.args.get("all") or "").lower() in {
            "1",
            "true",
            "yes",
        }
        include_archived = str(request.args.get("include_archived") or "").lower() in {
            "1",
            "true",
            "yes",
        }
        return jsonify(
            api.get_vibe_agents(
                backend=request.args.get("backend") or None,
                include_disabled=include_disabled,
                include_archived=include_archived,
                user_context=user_context,
            )
        )
    except (ValueError, PermissionError) as exc:
        return _ui_server()._vibe_agent_error_response(exc)


def vibe_agent_get(name):
    from vibe import api

    try:
        return jsonify(api.get_vibe_agent(name, user_context=getattr(g, "authorization_context", None)))
    except (ValueError, PermissionError) as exc:
        return _ui_server()._vibe_agent_error_response(exc)


def vibe_agents_post():
    from vibe import api

    try:
        return _vibe_agent_result_response(
            api.create_vibe_agent(
                request.json or {},
                user_context=getattr(g, "authorization_context", None),
            )
        )
    except (ValueError, PermissionError) as exc:
        return _ui_server()._vibe_agent_error_response(exc)


def vibe_agents_import_post():
    from vibe import api

    try:
        return _vibe_agent_result_response(
            api.import_vibe_agents(
                request.json or {},
                user_context=getattr(g, "authorization_context", None),
            )
        )
    except (ValueError, PermissionError) as exc:
        return _ui_server()._vibe_agent_error_response(exc)


def vibe_agents_default_post():
    from vibe import api

    payload = request.json or {}
    try:
        return _vibe_agent_result_response(
            api.set_default_vibe_agent(
                payload.get("name") or "",
                user_context=getattr(g, "authorization_context", None),
            )
        )
    except (ValueError, PermissionError) as exc:
        return _ui_server()._vibe_agent_error_response(exc)


def vibe_agent_patch(name):
    from vibe import api

    try:
        return _vibe_agent_result_response(
            api.update_vibe_agent(
                name,
                request.json or {},
                user_context=getattr(g, "authorization_context", None),
            )
        )
    except (ValueError, PermissionError) as exc:
        return _ui_server()._vibe_agent_error_response(exc)


async def vibe_agent_delete(name):
    from vibe import api

    ui_server = _ui_server()
    try:
        result = await asyncio.to_thread(
            api.remove_vibe_agent,
            name,
            user_context=getattr(g, "authorization_context", None),
        )
    except (ValueError, PermissionError) as exc:
        return ui_server._vibe_agent_error_response(exc)
    bot_session_id = result.pop("bot_session_id", None)
    if result.get("ok") and bot_session_id:
        # No Bot can reconnect to a deleted Agent's Session: it is archived as from its own page.
        archived = await ui_server.sessions_archive(bot_session_id)
        status = archived[1] if isinstance(archived, tuple) and len(archived) > 1 else 200
        # The Agent is deleted either way. A lost controller reply answers 503 even when the archive committed, so
        # what is stored decides (None: unread); a kept Session is named so DELETE /api/sessions/{id} can finish it,
        # since deleting the Agent again cannot.
        committed = True if status == 200 else await asyncio.to_thread(api.session_is_archived, bot_session_id)
        result["bot_session"] = {"id": bot_session_id, "archived": committed}
        if status != 200 and committed:
            # The archive handler stopped at the lost reply: finish its best-effort follow-ups here.
            ui_server._publish_session_archived(bot_session_id)
            asyncio.get_running_loop().create_task(ui_server._archive_cancel_turn(bot_session_id))
            # Its revoked Vault grants were not named in the lost reply, so none were released from the agent.
            result["bot_session"]["vault_grants_released"] = False
        if status != 200:
            ui_server.logger.info(
                "Archiving the Session %s of the deleted Agent %s answered %s; stored as archived: %s",
                bot_session_id, name, status, committed,
            )
    return _vibe_agent_result_response(result)


# --- Bots (docs/plans/bots.md "Web API"): every route is the instance Owner's. ---


def _bot_error_response(exc: Exception):
    from core.bots import BotError
    from vibe.authorization import InstanceAuthorizationError

    ui_server = _ui_server()
    if isinstance(exc, InstanceAuthorizationError):
        return jsonify({"ok": False, "error": "instance_access_forbidden", "required_role": exc.minimum_role}), 403
    if (code := ui_server._main_bot_unavailable_code(exc)) is not None:
        return ui_server._main_bot_conflict(code)
    if isinstance(exc, BotError):
        lang = ui_server._request_ui_language()
        key = f"error.bots.{exc.code}"
        values = {"handle": "", **exc.details}
        if "main" in values and not values["main"]:
            # The main Bot's empty display name reads as its localized default.
            values["main"] = t("error.bots.mainBotDefaultName", lang)
        message = t(key, lang, **values)
        return ui_server._coded_error_response(
            exc.code, str(exc) if message == key else message, exc.status, details=exc.details
        )
    if isinstance(exc, PermissionError):
        return jsonify({"ok": False, "error": "instance_access_forbidden", "required_role": "member"}), 403
    raise exc


def bots_list():
    from sqlalchemy import select

    from core.bots import BotService, bot_limit_payload
    from core.vibe_agents import VibeAgentStore
    from storage.db import get_cached_sqlite_engine
    from storage.models import agent_sessions

    ui_server = _ui_server()
    unavailable = None
    context = g.authorization_context
    try:
        if context.can_manage_instance:
            store = VibeAgentStore(track_changes=False)
            try:
                with BotService(store) as service:
                    try:
                        service.ensure_main_bot(authorization_context=context)
                    except Exception as exc:
                        unavailable = ui_server._main_bot_unavailable_code(exc)
                        if unavailable is None:
                            raise
            finally:
                store.close()
        with get_cached_sqlite_engine(read_only=True).connect() as conn:
            conn.exec_driver_sql("BEGIN")
            bots = BotService.roster(conn, authorization_context=context)
            from storage.quota_waits import visible_heads

            holds = visible_heads(conn, (bot.session_id for bot in bots), context=context)
            if not context.can_manage_instance:
                statuses = dict(conn.execute(
                    select(agent_sessions.c.id, agent_sessions.c.agent_status)
                    .where(agent_sessions.c.id.in_([bot.session_id for bot in bots]))
                ).all())
                rows = [{**bot.roster_payload(), "agent_status": statuses.get(bot.session_id) or "idle"} for bot in bots]
            else:
                rows = [bot.to_payload() for bot in bots]
            from vibe.ui_bot_card import add_roster_facts

            add_roster_facts(conn, rows, context)
            for bot, row in zip(bots, rows, strict=True):
                if wait := holds.get(bot.session_id):
                    row.update(agent_status="waiting_for_quota", waiting_for_quota=wait)
            if not context.can_manage_instance:
                return jsonify({"ok": True, "bots": rows})
    except Exception as exc:
        return _bot_error_response(exc)
    result = {"ok": True, "bots": rows, "limit": bot_limit_payload(bots)}
    if unavailable is not None:
        result["main_bot_unavailable"] = unavailable
    return jsonify(result)


def bots_create():
    from core.bots import BotService

    payload = request.json or {}
    try:
        context = _ui_server()._bot_manager_context()
        with BotService() as service:
            bot = service.create_bot(
                display_name=payload.get("display_name"),
                handle=payload.get("handle"),
                role=payload.get("role"),
                avatar=payload.get("avatar"),
                model=payload.get("model"),
                reasoning_effort=payload.get("reasoning_effort"),
                authorization_context=context,
            )
    except Exception as exc:
        return _bot_error_response(exc)
    return jsonify({"ok": True, "bot": bot.to_payload()}), 201


def bots_set():
    from core.bots import BotService

    payload = request.json or {}
    try:
        context = _ui_server()._bot_manager_context()
        with BotService() as service:
            bot = service.set_bot(
                str(payload.get("agent_name") or ""),
                display_name=payload.get("display_name"),
                avatar=payload.get("avatar"),
                authorization_context=context,
            )
    except Exception as exc:
        return _bot_error_response(exc)
    return jsonify({"ok": True, "bot": bot.to_payload()})


def bots_from_chat():
    from core.bots import BotService
    from vibe.sse_broker import broker

    payload = request.json or {}
    try:
        context = _ui_server()._bot_manager_context()
        with BotService() as service:
            bot, transition = service.promote_chat(
                str(payload.get("session_id") or ""),
                display_name=payload.get("display_name"),
                authorization_context=context,
            )
    except Exception as exc:
        return _bot_error_response(exc)
    # Omit ``project_id`` so TopicListStore treats the promoted chat as removed from
    # ordinary topic lists (Project or root), while ``previous_project_id`` lets both
    # Managers and Project Viewers drop it from its former place immediately.
    broker.publish(
        "session.activity",
        {
            "event": "moved",
            "session_id": bot.session_id,
            "previous_project_id": transition.get("previous_project_id"),
        },
    )
    return jsonify({"ok": True, "bot": bot.to_payload()}), 201


async def bots_handle_suggestion():
    """A free handle for a new Bot and where it came from: ``model`` or ``transliteration`` (D2)."""

    from core.bot_handles import MODEL_BUDGET_SECONDS, needs_model, suggest_handle
    from core.bots import BotError
    from vibe import internal_client

    ui_server = _ui_server()
    payload = request.json or {}
    display_name = " ".join(str(payload.get("display_name") or "").split())
    role = str(payload.get("role") or "")
    try:
        ui_server._bot_manager_context()
        if not display_name:
            raise BotError("bot_display_name_required", "A Bot needs a display name")
    except Exception as exc:
        return _bot_error_response(exc)
    proposal = None
    if needs_model(display_name):
        try:
            proposal = await asyncio.wait_for(
                internal_client.propose_bot_handle(display_name, role, timeout=MODEL_BUDGET_SECONDS + 1),
                timeout=MODEL_BUDGET_SECONDS + 1,
            )
        except Exception:
            # No controller, no route, or no answer in time: the handle comes from transliteration.
            proposal = None

    def suggest() -> tuple[str, str]:
        with ui_server._projects_engine().connect() as conn:
            return suggest_handle(conn, display_name=display_name, proposal=proposal)

    handle, source = await asyncio.to_thread(suggest)
    return jsonify({"ok": True, "handle": handle, "source": source})


def bots_update(handle):
    from core.bots import BotService

    payload = request.json or {}
    editable = ("display_name", "avatar", "hide_details", "voice")
    fields = {key: payload[key] for key in editable if key in payload}
    unknown = sorted(set(payload) - set(editable))
    try:
        context = _ui_server()._bot_manager_context()
        if unknown or not fields:
            from core.bots import BotError

            raise BotError("bot_update_invalid", "Invalid Bot update")
        with BotService() as service:
            bot = service.update_bot(handle, authorization_context=context, **fields)
    except Exception as exc:
        return _bot_error_response(exc)
    return jsonify({"ok": True, "bot": bot.to_payload()})


def bots_removal_preview(handle):
    from core.bots import BotService

    try:
        with BotService() as service:
            counts = service.removal_preview(handle, authorization_context=_ui_server()._bot_manager_context())
        return jsonify({"ok": True, "counts": counts})
    except Exception as exc:
        return _bot_error_response(exc)


def bots_remove(handle):
    from core.bots import BotService
    from vibe.sse_broker import broker

    try:
        context = _ui_server()._bot_manager_context()
        with BotService() as service:
            bot = service.remove_bot(handle, authorization_context=context)
    except Exception as exc:
        return _bot_error_response(exc)
    if bot.returned_chat:
        # Omit ``previous_project_id`` (it lived among Bots, not in the topic list) and supply
        # the restored ``project_id`` (active Project id or None for root) + ``scope_id``.
        broker.publish(
            "session.activity",
            {
                "event": "moved",
                "session_id": bot.returned_chat["session_id"],
                "project_id": bot.returned_chat["project_id"],
                "scope_id": bot.returned_chat["scope_id"],
            },
        )
    response = {
        "ok": True,
        "removed": bot.handle,
        "agent_name": bot.agent.name,
        "session_id": bot.session_id,
        "counts": bot.removal_counts,
    }
    if bot.returned_chat:
        response["returned_chat"] = bot.returned_chat
    return jsonify(response)


async def bots_avatar_upload(handle: str, starlette_request: FastAPIRequest):
    """Store an uploaded image as the Bot's ``avatar.png``: the request body is the image itself."""

    async def handler():
        from core.bots import AVATAR_MAX_UPLOAD_BYTES, BotError, BotService

        try:
            context = _ui_server()._bot_manager_context()
            length = starlette_request.headers.get("content-length")
            if length is not None and length.isdigit() and int(length) > AVATAR_MAX_UPLOAD_BYTES:
                raise BotError("bot_avatar_too_large", "The avatar upload is larger than 10 MB", status=413)
            data = bytearray()
            async for chunk in starlette_request.stream():
                data.extend(chunk)
                if len(data) > AVATAR_MAX_UPLOAD_BYTES:
                    raise BotError("bot_avatar_too_large", "The avatar upload is larger than 10 MB", status=413)

            def store():
                with BotService() as service:
                    return service.set_avatar_image(handle, bytes(data), authorization_context=context)

            bot = await asyncio.to_thread(store)
        except Exception as exc:
            return _bot_error_response(exc)
        return jsonify({"ok": True, "bot": bot.to_payload()})

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


def bots_avatar(handle):
    from core.bots import BotService
    from storage.db import get_cached_sqlite_engine

    try:
        with get_cached_sqlite_engine(read_only=True).connect() as conn:
            conn.exec_driver_sql("BEGIN")
            path = BotService.roster_avatar_path(conn, handle, authorization_context=g.authorization_context)
    except Exception as exc:
        return _bot_error_response(exc)
    response = _ui_server().send_file(path, mimetype="image/png")
    response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    return response


def register_agents_bots_routes(app) -> None:
    app.route("/api/agents", methods=["GET"])(vibe_agents_get)
    app.route("/api/agents/<name>", methods=["GET"])(vibe_agent_get)
    app.route("/api/agents", methods=["POST"])(vibe_agents_post)
    app.route("/api/agents/import", methods=["POST"])(vibe_agents_import_post)
    app.route("/api/agents/default", methods=["POST"])(vibe_agents_default_post)
    app.route("/api/agents/<name>", methods=["PATCH"])(vibe_agent_patch)
    app.route("/api/agents/<name>", methods=["DELETE"])(vibe_agent_delete)

    from core import binding_notice
    from vibe.ui_bot_card import bot_card

    app.route("/api/bots", methods=["GET"])(binding_notice.then_tell(bots_list))
    app.route("/api/bots/<handle>/card", methods=["GET"])(bot_card)
    app.route("/api/bots", methods=["POST"])(bots_create)
    app.route("/api/bots/set", methods=["POST"])(bots_set)
    app.route("/api/bots/from-chat", methods=["POST"])(bots_from_chat)
    app.route("/api/bots/handle-suggestion", methods=["POST"])(bots_handle_suggestion)
    app.route("/api/bots/<handle>", methods=["PATCH"])(bots_update)
    app.route("/api/bots/<handle>/remove-preview", methods=["GET"])(bots_removal_preview)
    app.route("/api/bots/<handle>", methods=["DELETE"])(bots_remove)
    app.put("/api/bots/{handle}/avatar", include_in_schema=False)(bots_avatar_upload)
    app.route("/api/bots/<handle>/avatar", methods=["GET"])(bots_avatar)
