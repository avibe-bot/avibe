"""Model Hub and source-filter HTTP routes extracted from ``vibe.ui_server``."""

from __future__ import annotations

import asyncio

from fastapi import Request as FastAPIRequest

from vibe.ui_compat import jsonify, request


def _ui_server():
    from vibe import ui_server

    return ui_server


def _model_hub_service():
    from vibe.model_hub_client import ModelHubRemoteService

    ui_server = _ui_server()
    if ui_server._MODEL_HUB_SERVICE is None:
        ui_server._MODEL_HUB_SERVICE = ModelHubRemoteService()
    return ui_server._MODEL_HUB_SERVICE


def _model_hub_success(**payload):
    from core.handlers.model_hub.service import CONTRACT_VERSION

    return jsonify({"ok": True, "contract_version": CONTRACT_VERSION, **payload})


def _model_hub_error(exc):
    from core.handlers.model_hub.service import CONTRACT_VERSION

    body = {"ok": False, "contract_version": CONTRACT_VERSION, "error": exc.code}
    if exc.detail:
        body["detail"] = exc.detail
    body.update(exc.data)
    return jsonify(body), exc.status


def _model_hub_json_object(error: str = "discovery_failed", *, status: int = 400):
    from core.handlers.model_hub import ModelHubError

    payload = request.json
    if not isinstance(payload, dict):
        raise ModelHubError(error, status=status)
    return payload


def model_hub_sources_get():
    from core.handlers.model_hub import ModelHubError

    try:
        return _model_hub_success(sources=_ui_server()._model_hub_service().list_sources())
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_sources_observe_post():
    from core.handlers.model_hub import ModelHubError

    try:
        result = await _ui_server()._model_hub_service().observe_source(
            _model_hub_json_object("discovery_failed")
        )
        return _model_hub_success(**result)
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_sources_post():
    from core.handlers.model_hub import ModelHubError

    try:
        result = await _ui_server()._model_hub_service().create_source(_model_hub_json_object())
        return _model_hub_success(**result), 201
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_sources_patch(source_id):
    from core.handlers.model_hub import ModelHubError

    try:
        result = await _ui_server()._model_hub_service().patch_source(source_id, _model_hub_json_object())
        return _model_hub_success(**result)
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_source_probe(source_id):
    from core.handlers.model_hub import ModelHubError
    from core.services import settings as settings_service

    try:
        result = await _ui_server()._model_hub_service().probe_source(
            source_id,
            _model_hub_json_object(),
            language=(await asyncio.to_thread(settings_service.load_config_or_default)).language,
        )
        return _model_hub_success(probe=result)
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_source_credential_put(source_id):
    from core.handlers.model_hub import ModelHubError

    try:
        result = await _ui_server()._model_hub_service().replace_credential(
            source_id,
            _model_hub_json_object(),
        )
        return _model_hub_success(**result)
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_source_reenable_post(source_id):
    from core.handlers.model_hub import ModelHubError

    try:
        if request.json not in (None, {}):
            raise ModelHubError("discovery_failed")
        result = await _ui_server()._model_hub_service().reenable_search_source(source_id)
        return _model_hub_success(**result)
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_source_reauth_post(source_id):
    from core.handlers.model_hub import ModelHubError

    try:
        result = await _ui_server()._model_hub_service().reauth_source(
            source_id,
            _model_hub_json_object(),
        )
        return _model_hub_success(**result)
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_sources_delete(source_id):
    from core.handlers.model_hub import ModelHubError

    ui_server = _ui_server()
    try:
        force = str(request.args.get("force") or "").lower() in ui_server._TRUE_BOOL_STRINGS
        payload = request.json
        if payload is None:
            payload = {}
        if not isinstance(payload, dict) or set(payload) - {
            "would_remove_hops",
            "would_interrupt",
        }:
            raise ModelHubError("invalid_source_order")
        result = await ui_server._model_hub_service().delete_source(
            source_id,
            force=force,
            confirmed_remove_hops=payload.get("would_remove_hops"),
            confirmed_interruptions=payload.get("would_interrupt"),
        )
        return _model_hub_success(**result)
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_sources_refresh(source_id):
    from core.handlers.model_hub import ModelHubError

    try:
        payload = request.json
        if payload is None:
            payload = {}
        if not isinstance(payload, dict) or set(payload) - {
            "force",
            "would_remove_hops",
            "would_interrupt",
        }:
            raise ModelHubError("invalid_source_order")
        result = await _ui_server()._model_hub_service().refresh_source(
            source_id,
            force=payload.get("force") is True,
            confirmed_remove_hops=payload.get("would_remove_hops"),
            confirmed_interruptions=payload.get("would_interrupt"),
        )
        return _model_hub_success(**result)
    except ModelHubError as exc:
        return _model_hub_error(exc)


def model_hub_agents_get():
    from core.handlers.model_hub import ModelHubError

    try:
        service = _ui_server()._model_hub_service()
        refresh_cli_presence = request.args.get("refresh_cli_presence") == "1"
        return _model_hub_success(
            agents=(
                service.list_agents(refresh_cli_presence=True)
                if refresh_cli_presence
                else service.list_agents()
            )
        )
    except ModelHubError as exc:
        return _model_hub_error(exc)


def model_hub_agent_sources_get(backend):
    from core.handlers.model_hub import ModelHubError

    try:
        return _model_hub_success(agent=_ui_server()._model_hub_service().get_agent_sources(backend))
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_agent_sources_put(backend):
    from core.handlers.model_hub import ModelHubError

    try:
        agent = await _ui_server()._model_hub_service().set_agent_sources(
            backend,
            _model_hub_json_object("invalid_source_order"),
        )
        return _model_hub_success(agent=agent)
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_agent_chains_reorder_post(backend):
    from core.handlers.model_hub import ModelHubError

    try:
        payload = request.json
        if payload is None:
            if request.has_body:
                raise ModelHubError("invalid_source_order")
            payload = {}
        if not isinstance(payload, dict) or set(payload) - {"order", "force", "would_remove_hops", "would_interrupt"} or (
            "force" in payload and not isinstance(payload["force"], bool)
        ):
            raise ModelHubError("invalid_source_order")
        if "order" in payload:
            agent = await _ui_server()._model_hub_service().reorder_agent_chains(
                backend,
                payload["order"],
                force=payload.get("force") is True,
                confirmed_remove_hops=payload.get("would_remove_hops"),
                confirmed_interruptions=payload.get("would_interrupt"),
            )
        else:
            agent = await _ui_server()._model_hub_service().reorder_agent_chains(backend)
        return _model_hub_success(agent=agent)
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_agent_mode_patch(backend):
    from core.handlers.model_hub import ModelHubError

    try:
        agent = await _ui_server()._model_hub_service().set_agent_mode(
            backend,
            _model_hub_json_object("mode_switch_blocked").get("mode"),
        )
        return _model_hub_success(agent=agent)
    except ModelHubError as exc:
        return _model_hub_error(exc)


def model_hub_agent_models_get(backend):
    from core.handlers.model_hub import ModelHubError
    from storage.configured_assistants import configured_id

    if configured_id(backend):
        from vibe.api import agent_model_options

        options = agent_model_options(backend)
        if not options["ok"]:
            return jsonify({"ok": False, "error": "assistant_not_found"}), 404
        return _model_hub_success(agent={
            "backend": backend, "mode": "direct", "source": "assistant_trial",
            "catalog_models": [{"id": row["value"], "display_name": row["label"], "routeable": True,
                                "reasoning_efforts": row["reasoning_efforts"]} for row in options["models"]],
        })

    try:
        agent = _ui_server()._model_hub_service().get_agent_sources(backend)
        picker_agent = {
            "backend": agent["backend"],
            "mode": agent["mode"],
        }
        if "catalog_models" in agent:
            picker_agent["catalog_models"] = agent["catalog_models"]
        return _model_hub_success(agent=picker_agent)
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_agent_models_put(backend):
    from core.handlers.model_hub import ModelHubError

    try:
        payload = _model_hub_json_object("mapping_target_unavailable")
        if set(payload) - {
            "baseline",
            "models",
            "expected_suppliers",
            "renames",
            "force",
            "would_remove_hops",
            "would_interrupt",
        }:
            raise ModelHubError("mapping_target_unavailable")
        result = await _ui_server()._model_hub_service().set_agent_models(
            backend,
            payload.get("baseline"),
            payload.get("models"),
            **({"renames": payload["renames"]} if "renames" in payload else {}),
            expected_suppliers=payload.get("expected_suppliers"),
            force=payload.get("force") is True,
            confirmed_remove_hops=payload.get("would_remove_hops"),
            confirmed_interruptions=payload.get("would_interrupt"),
        )
        return _model_hub_success(**result)
    except ModelHubError as exc:
        return _model_hub_error(exc)


def model_hub_agent_model_candidates_get(backend):
    from core.handlers.model_hub import ModelHubError

    ui_server = _ui_server()
    try:
        candidates = ui_server._model_hub_service().agent_model_candidates(backend)
        if backend == "vibey" and candidates.get("new_model_ids"):
            from core.handlers.model_hub.new_model_hint import visible_hint_ids

            account = ui_server._vibey_hint_account()
            candidates = {**candidates, "new_model_ids": (
                visible_hint_ids(account, candidates["new_model_ids"]) if account else []
            )}
        return _model_hub_success(candidates=candidates)
    except ModelHubError as exc:
        return _model_hub_error(exc)


def model_hub_models_dev_get():
    from core.handlers.model_hub import ModelHubError

    try:
        query = request.args.get("query")
        if request.args.get("refresh") == "if-stale":
            matches = _ui_server()._model_hub_service().models_dev_matches(
                query,
                refresh_if_stale=True,
            )
        else:
            matches = _ui_server()._model_hub_service().models_dev_matches(query)
        return _model_hub_success(matches=matches)
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_source_models_post(source_id):
    from core.handlers.model_hub import ModelHubError

    try:
        source = await _ui_server()._model_hub_service().add_custom_model(
            source_id,
            _model_hub_json_object("mapping_target_unavailable"),
        )
        return _model_hub_success(source=source), 201
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_source_models_patch(source_id, model_id):
    from core.handlers.model_hub import ModelHubError

    try:
        source = await _ui_server()._model_hub_service().update_model_reasoning_efforts(
            source_id,
            model_id,
            _model_hub_json_object("mapping_target_unavailable"),
        )
        return _model_hub_success(source=source)
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_source_models_delete(source_id, model_id):
    from core.handlers.model_hub import ModelHubError

    try:
        payload = _model_hub_json_object("mapping_target_unavailable")
        result = await _ui_server()._model_hub_service().delete_custom_model(
            source_id,
            model_id,
            force=payload.get("force") is True,
            confirmed_remove_hops=payload.get("would_remove_hops"),
            confirmed_interruptions=payload.get("would_interrupt"),
        )
        return _model_hub_success(**result)
    except ModelHubError as exc:
        return _model_hub_error(exc)


def model_hub_events_get():
    from core.handlers.model_hub import ModelHubError

    try:
        limit = int(request.args.get("limit") or 20)
    except (TypeError, ValueError):
        limit = 20
    try:
        events = _ui_server()._model_hub_service().list_events(limit=limit, before=request.args.get("before") or None)
        return _model_hub_success(events=events)
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_usage_get(starlette_request: FastAPIRequest):
    # Native rather than on the compat surface, and awaited rather than called:
    # this read blocks on the lock the usage ledger's writers hold across an
    # fsync, so reaching it from a threadpool worker would occupy that worker for
    # as long as the disk takes. The controller side of the same rule is in
    # `rpc.py`, which keeps the read off the event loop there.
    async def handler():
        from core.handlers.model_hub import ModelHubError
        from core.handlers.model_hub.usage import USAGE_DEFAULT_WINDOW_DAYS, USAGE_WINDOW_KEYS

        try:
            query = starlette_request.query_params
            has_days = "days" in query
            has_window = "window" in query
            if has_days and has_window:
                raise ModelHubError("invalid_parameter", status=400)
            if has_window:
                windows = query.getlist("window")
                window = windows[0]
                if window not in USAGE_WINDOW_KEYS or any(value != window for value in windows):
                    raise ModelHubError("invalid_parameter", status=400)
                usage = await _ui_server()._model_hub_service().usage_summary(window=window)
            else:
                try:
                    days = int(query.get("days") or USAGE_DEFAULT_WINDOW_DAYS)
                except (TypeError, ValueError):
                    days = USAGE_DEFAULT_WINDOW_DAYS
                usage = await _ui_server()._model_hub_service().usage_summary(days=days)
            return _model_hub_success(usage=usage)
        except ModelHubError as exc:
            return _model_hub_error(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def model_hub_quota_get(starlette_request: FastAPIRequest):
    # Native and awaited: a read may wait (bounded) on vendor quota calls.
    async def handler():
        from core.handlers.model_hub import ModelHubError

        try:
            quota = await _ui_server()._model_hub_service().quota_summary()
            return _model_hub_success(quota=quota)
        except ModelHubError as exc:
            return _model_hub_error(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def model_hub_quota_refresh(starlette_request: FastAPIRequest):
    async def handler():
        from core.handlers.model_hub import ModelHubError

        try:
            quota = await _ui_server()._model_hub_service().quota_summary(force=True)
            return _model_hub_success(quota=quota)
        except ModelHubError as exc:
            return _model_hub_error(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def _model_hub_balance(starlette_request: FastAPIRequest, *, force: bool):
    async def handler():
        from core.handlers.model_hub import ModelHubError

        try:
            balance = await _ui_server()._model_hub_service().balance_summary(force=force)
            return _model_hub_success(balance=balance)
        except ModelHubError as exc:
            return _model_hub_error(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def model_hub_balance_get(starlette_request: FastAPIRequest):
    return await _model_hub_balance(starlette_request, force=False)


async def model_hub_balance_refresh(starlette_request: FastAPIRequest):
    return await _model_hub_balance(starlette_request, force=True)


async def model_hub_use_reset_card(source_id: str, starlette_request: FastAPIRequest):
    # Spends a consumable that cannot be given back. Admitted like every other
    # Owner-level change (`http_authorization_policy`): a signed-in Owner, or a
    # caller the instance treats as its Owner by where the request comes from.
    async def handler():
        from core.handlers.model_hub import ModelHubError

        try:
            # The client checks the body in this process: only a Source id, one kind and a count reach the controller.
            result = await _ui_server()._model_hub_service().use_reset_card(
                source_id, _model_hub_json_object("invalid_parameter")
            )
            return _model_hub_success(**result)
        except ModelHubError as exc:
            return _model_hub_error(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def model_hub_hosted_tools_get(starlette_request: FastAPIRequest):
    async def handler():
        from core.handlers.model_hub import ModelHubError

        try:
            return _model_hub_success(**await _ui_server()._model_hub_service().hosted_tools_status())
        except ModelHubError as exc:
            return _model_hub_error(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def model_hub_source_filter_get(starlette_request: FastAPIRequest):
    async def handler():
        from core.handlers.model_hub import ModelHubError

        try:
            return _model_hub_success(**await _ui_server()._model_hub_service().source_filter_status())
        except ModelHubError as exc:
            return _model_hub_error(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def model_hub_source_filter_put(starlette_request: FastAPIRequest):
    async def handler():
        from core.handlers.model_hub import ModelHubError

        try:
            body = _model_hub_json_object("invalid_parameter")
            return _model_hub_success(**await _ui_server()._model_hub_service().set_source_filter(body))
        except ModelHubError as exc:
            return _model_hub_error(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def model_hub_source_filter_sessions(starlette_request: FastAPIRequest):
    async def handler():
        from core.handlers.model_hub import ModelHubError

        try:
            query = dict(starlette_request.query_params)
            if set(query) - {"q", "include_background", "page", "limit"}:
                raise ModelHubError("invalid_parameter", status=400)
            background = query.get("include_background", "false")
            if background not in {"true", "false", "1", "0"}:
                raise ModelHubError("invalid_parameter", status=400)
            try:
                page, limit = int(query.get("page", "1")), int(query.get("limit", "50"))
            except ValueError:
                raise ModelHubError("invalid_parameter", status=400) from None
            return _model_hub_success(**await _ui_server()._model_hub_service().source_filter_sessions({
                "q": query.get("q", ""), "include_background": background in {"true", "1"},
                "page": page, "limit": limit,
            }))
        except ModelHubError as exc:
            return _model_hub_error(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


def _rewrite_log_response(starlette_request: FastAPIRequest, action: str, entry_id: str | None = None):
    """Run SQLite and potentially large detail serialization on the Web worker pool."""
    from core.handlers.model_hub import ModelHubError
    from storage import source_filter_log as log

    params = starlette_request.query_params
    query = dict(params)
    try:
        if len(query) != len(params.multi_items()) or not all(query.values()):
            raise ValueError
        if action == "list":
            limit = int(query.pop("limit", "50"))
            if not 1 <= limit <= 200 or set(query) - {"outcome", "session_id", "tool", "cursor"}:
                raise ValueError
            cursor = None
            if "cursor" in query:
                stamp, _, key = query.pop("cursor").partition("|")
                if not key:
                    raise ValueError
                cursor = (log.timestamp(stamp), key)
            return _model_hub_success(**log.list_entries(limit=limit, cursor=cursor, **query))
        if action == "by-call":
            session_id = query.pop("session_id", None)
            ref, tool, at = query.pop("call_ref", None), query.pop("tool", None), query.pop("at", None)
            if query or not session_id or bool(tool) != bool(at) or not (ref or at):
                raise ValueError
            return _model_hub_success(**log.by_call(session_id, ref, tool, log.timestamp(at) if at else None))
        if query:
            raise ValueError  # In particular never silently turn a filtered DELETE into clear-all.
        if action == "delete":
            if request.has_body:
                raise ValueError
            deleted = log.delete(entry_id)
            if deleted or entry_id is None:
                return _model_hub_success(deleted=deleted)
        elif action == "detail" and entry_id:
            entry = log.detail(entry_id)
            if entry is not None:
                return _model_hub_success(entry=entry)
        return _model_hub_error(ModelHubError("not_found_error", status=404))
    except (ValueError, OverflowError):
        return _model_hub_error(ModelHubError("invalid_parameter", status=400))
    except log.LogUnavailable:
        return _model_hub_error(ModelHubError("source_filter_log_unavailable", status=503))


async def _dispatch_rewrite_log(starlette_request: FastAPIRequest, action: str, entry_id: str | None = None):
    async def handler():
        return await asyncio.to_thread(_rewrite_log_response, starlette_request, action, entry_id)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def rewrite_log_list(starlette_request: FastAPIRequest):
    return await _dispatch_rewrite_log(starlette_request, "list")


async def rewrite_log_by_call(starlette_request: FastAPIRequest):
    return await _dispatch_rewrite_log(starlette_request, "by-call")


async def rewrite_log_detail(entry_id: str, starlette_request: FastAPIRequest):
    return await _dispatch_rewrite_log(starlette_request, "detail", entry_id)


async def rewrite_log_delete(entry_id: str, starlette_request: FastAPIRequest):
    return await _dispatch_rewrite_log(starlette_request, "delete", entry_id)


async def rewrite_log_clear(starlette_request: FastAPIRequest):
    return await _dispatch_rewrite_log(starlette_request, "delete")


async def model_hub_hosted_tool_put(tool: str, starlette_request: FastAPIRequest):
    async def handler():
        from core.handlers.model_hub import ModelHubError

        try:
            status = await _ui_server()._model_hub_service().set_hosted_tool(
                tool, _model_hub_json_object("invalid_parameter")
            )
            return _model_hub_success(**status)
        except ModelHubError as exc:
            return _model_hub_error(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def model_hub_hosted_tool_clear(tool: str, starlette_request: FastAPIRequest):
    async def handler():
        from core.handlers.model_hub import ModelHubError

        try:
            status = await _ui_server()._model_hub_service().clear_hosted_refusals(
                tool, _model_hub_json_object("invalid_parameter")
            )
            return _model_hub_success(**status)
        except ModelHubError as exc:
            return _model_hub_error(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def model_hub_search_service_retry(source_id: str, starlette_request: FastAPIRequest):
    async def handler():
        from core.handlers.model_hub import ModelHubError

        try:
            if _model_hub_json_object("invalid_parameter"):
                raise ModelHubError("invalid_parameter", status=400)
            await _ui_server()._model_hub_service().clear_service_cooldown(source_id)
            return _model_hub_success()
        except ModelHubError as exc:
            return _model_hub_error(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def model_hub_fetch_service_retry(source_id: str, starlette_request: FastAPIRequest):
    async def handler():
        from core.handlers.model_hub import ModelHubError

        try:
            if _model_hub_json_object("invalid_parameter"):
                raise ModelHubError("invalid_parameter", status=400)
            await _ui_server()._model_hub_service().clear_service_cooldown(source_id, tool="web_fetch")
            return _model_hub_success()
        except ModelHubError as exc:
            return _model_hub_error(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def model_hub_source_evidence_clear(source_id: str, starlette_request: FastAPIRequest):
    async def handler():
        from core.handlers.model_hub import ModelHubError

        try:
            result = await _ui_server()._model_hub_service().clear_source_evidence(
                source_id, _model_hub_json_object("invalid_parameter"),
            )
            return _model_hub_success(**result)
        except ModelHubError as exc:
            return _model_hub_error(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def model_hub_bots_get(starlette_request: FastAPIRequest):
    async def handler():
        from config.v2_config import is_model_hub_enabled
        from core.handlers.model_hub import ModelHubError

        if not is_model_hub_enabled():
            from core.handlers.model_hub.bot_supply import read_bot_supply

            return _model_hub_success(bots=await asyncio.to_thread(read_bot_supply, None, None, {}))
        try:
            return _model_hub_success(bots=await _ui_server()._model_hub_service().bot_supply())
        except ModelHubError as exc:
            # This read never relays provider or transport diagnostics.
            from core.handlers.model_hub.service import CONTRACT_VERSION

            return jsonify({"ok": False, "contract_version": CONTRACT_VERSION, "error": exc.code}), exc.status

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


def model_hub_agent_chains_get(backend):
    from core.handlers.model_hub import ModelHubError

    try:
        chains = _ui_server()._model_hub_service().agent_chains(backend)
        return _model_hub_success(chains=chains)
    except ModelHubError as exc:
        return _model_hub_error(exc)


def model_hub_agent_chain_get(backend):
    from core.handlers.model_hub import ModelHubError

    try:
        model_id = str(request.args.get("model") or "").strip()
        if not model_id:
            raise ModelHubError("mapping_target_unavailable", status=409)
        chain = _ui_server()._model_hub_service().agent_chain(backend, model_id)
        return _model_hub_success(chain=chain)
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_agent_chain_put(backend):
    from core.handlers.model_hub import ModelHubError

    try:
        model_id = str(request.args.get("model") or "").strip()
        if not model_id:
            raise ModelHubError("mapping_target_unavailable", status=409)
        result = await _ui_server()._model_hub_service().set_agent_chain(
            backend,
            model_id,
            _model_hub_json_object("mapping_target_unavailable"),
        )
        return _model_hub_success(**result)
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_agent_chain_delete(backend):
    from core.handlers.model_hub import ModelHubError

    try:
        model_id = str(request.args.get("model") or "").strip()
        result = await _ui_server()._model_hub_service().delete_agent_chain(
            backend, model_id,
            _model_hub_json_object("mapping_target_unavailable") if request.has_body else {},
        )
        return _model_hub_success(**result)
    except ModelHubError as exc:
        return _model_hub_error(exc)


def model_hub_agent_chain_preview(backend):
    from core.handlers.model_hub import ModelHubError

    try:
        model_id = str(request.args.get("model") or "").strip()
        chain = _ui_server()._model_hub_service().preview_agent_chain(
            backend, model_id, _model_hub_json_object("mapping_target_unavailable"),
        )
        return _model_hub_success(chain=chain)
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_agent_probe_post(backend):
    from core.handlers.model_hub import ModelHubError

    try:
        payload = request.json
        if payload is None:
            payload = {}
        if not isinstance(payload, dict) or set(payload) - {"model"}:
            raise ModelHubError("mapping_target_unavailable")
        model_id = payload.get("model")
        if model_id is not None and (
            not isinstance(model_id, str) or not model_id.strip()
        ):
            raise ModelHubError("mapping_target_unavailable")
        probe = await _ui_server()._model_hub_service().probe_agent(backend, model_id)
        return _model_hub_success(probe=probe)
    except ModelHubError as exc:
        return _model_hub_error(exc)


def model_hub_turn_provenance_get(turn_id):
    from core.handlers.model_hub import ModelHubError

    try:
        provenance = _ui_server()._model_hub_service().get_turn_provenance(turn_id)
        return _model_hub_success(provenance=provenance)
    except ModelHubError as exc:
        return _model_hub_error(exc)


def model_hub_model_provenance_get(backend):
    from core.handlers.model_hub import ModelHubError

    try:
        provenance = _ui_server()._model_hub_service().get_model_provenance(backend, request.args.get("model"))
        return _model_hub_success(provenance=provenance)
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_oauth_start():
    from core.handlers.model_hub import ModelHubError

    try:
        return _model_hub_success(
            **await _ui_server()._model_hub_service().oauth_start(_model_hub_json_object("flow_not_found"))
        )
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_oauth_status(flow_id):
    from core.handlers.model_hub import ModelHubError

    try:
        return _model_hub_success(**await _ui_server()._model_hub_service().oauth_status(flow_id))
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_oauth_submit():
    from core.handlers.model_hub import ModelHubError

    try:
        return _model_hub_success(
            **await _ui_server()._model_hub_service().oauth_submit(
                _model_hub_json_object("flow_not_found", status=404)
            )
        )
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_oauth_cancel():
    from core.handlers.model_hub import ModelHubError

    try:
        await _ui_server()._model_hub_service().oauth_cancel(
            _model_hub_json_object("flow_not_found", status=404).get("flow_id")
        )
        return _model_hub_success()
    except ModelHubError as exc:
        return _model_hub_error(exc)


def model_hub_migration_scan():
    from core.handlers.model_hub import ModelHubError

    try:
        return _model_hub_success(scan=_ui_server()._model_hub_service().migration_scan())
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_migration_apply():
    from core.handlers.model_hub import ModelHubError

    try:
        payload = _model_hub_json_object("migration_item_conflict", status=409)
        result = await _ui_server()._model_hub_service().migration_apply(
            payload.get("item_ids"), payload.get("clean_api_keys", False),
        )
        return _model_hub_success(**result)
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_runtime_status():
    from core.handlers.model_hub import ModelHubError

    try:
        return _model_hub_success(runtime=await _ui_server()._model_hub_service().runtime_status())
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_runtime_install():
    from core.handlers.model_hub import ModelHubError

    try:
        return _model_hub_success(runtime=await _ui_server()._model_hub_service().runtime_install())
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_runtime_start():
    from core.handlers.model_hub import ModelHubError

    try:
        payload = request.json
        automatic = isinstance(payload, dict) and payload.get("automatic") is True
        return _model_hub_success(runtime=await _ui_server()._model_hub_service().runtime_start(automatic=automatic))
    except ModelHubError as exc:
        return _model_hub_error(exc)


async def model_hub_runtime_stop():
    from core.handlers.model_hub import ModelHubError

    try:
        return _model_hub_success(runtime=await _ui_server()._model_hub_service().runtime_stop())
    except ModelHubError as exc:
        return _model_hub_error(exc)


def register_model_hub_routes(app) -> None:
    app.route("/api/models/sources", methods=["GET"])(model_hub_sources_get)
    app.route("/api/models/sources/observe", methods=["POST"])(model_hub_sources_observe_post)
    app.route("/api/models/sources", methods=["POST"])(model_hub_sources_post)
    app.route("/api/models/sources/<source_id>", methods=["PATCH"])(model_hub_sources_patch)
    app.route("/api/models/sources/<source_id>/probe", methods=["POST"])(model_hub_source_probe)
    app.route("/api/models/sources/<source_id>/credential", methods=["PUT"])(model_hub_source_credential_put)
    app.route("/api/models/sources/<source_id>/reenable", methods=["POST"])(model_hub_source_reenable_post)
    app.route("/api/models/sources/<source_id>/reauth", methods=["POST"])(model_hub_source_reauth_post)
    app.route("/api/models/sources/<source_id>", methods=["DELETE"])(model_hub_sources_delete)
    app.route("/api/models/sources/<source_id>/refresh", methods=["POST"])(model_hub_sources_refresh)
    app.route("/api/models/agents", methods=["GET"])(model_hub_agents_get)
    app.route("/api/models/agents/<backend>/sources", methods=["GET"])(model_hub_agent_sources_get)
    app.route("/api/models/agents/<backend>/sources", methods=["PUT"])(model_hub_agent_sources_put)
    app.route(
        "/api/models/agents/<backend>/chains/reorder",
        methods=["POST"],
        allow_malformed_json=True,
    )(model_hub_agent_chains_reorder_post)
    app.route("/api/models/agents/<backend>/mode", methods=["PATCH"])(model_hub_agent_mode_patch)
    app.route("/api/models/agents/<backend>/models", methods=["GET"])(model_hub_agent_models_get)
    app.route("/api/models/agents/<backend>/models", methods=["PUT"])(model_hub_agent_models_put)
    app.route("/api/models/agents/<backend>/models/candidates", methods=["GET"])(model_hub_agent_model_candidates_get)
    app.route("/api/models/catalog/models-dev", methods=["GET"])(model_hub_models_dev_get)
    app.route("/api/models/sources/<source_id>/models", methods=["POST"])(model_hub_source_models_post)
    app.route(
        "/api/models/sources/<source_id>/models/<path:model_id>",
        methods=["PATCH"],
    )(model_hub_source_models_patch)
    app.route(
        "/api/models/sources/<source_id>/models/<path:model_id>",
        methods=["DELETE"],
    )(model_hub_source_models_delete)
    app.route("/api/models/events", methods=["GET"])(model_hub_events_get)
    app.get("/api/models/usage", include_in_schema=False)(model_hub_usage_get)
    app.get("/api/models/quota", include_in_schema=False)(model_hub_quota_get)
    app.post("/api/models/quota/refresh", include_in_schema=False)(model_hub_quota_refresh)
    app.get("/api/models/balance", include_in_schema=False)(model_hub_balance_get)
    app.post("/api/models/balance/refresh", include_in_schema=False)(model_hub_balance_refresh)
    app.post("/api/models/sources/{source_id}/reset-cards/use", include_in_schema=False)(model_hub_use_reset_card)
    app.get("/api/models/hosted-tools", include_in_schema=False)(model_hub_hosted_tools_get)
    app.get("/api/settings/experimental/source-filter", include_in_schema=False)(model_hub_source_filter_get)
    app.put("/api/settings/experimental/source-filter", include_in_schema=False)(model_hub_source_filter_put)
    app.get("/api/settings/experimental/source-filter/sessions", include_in_schema=False)(
        model_hub_source_filter_sessions
    )
    log = "/api/settings/experimental/source-filter/log"
    app.get(log, include_in_schema=False)(rewrite_log_list)
    app.get(log + "/by-call", include_in_schema=False)(rewrite_log_by_call)
    app.get(log + "/{entry_id}", include_in_schema=False)(rewrite_log_detail)
    app.delete(log + "/{entry_id}", include_in_schema=False)(rewrite_log_delete)
    app.delete(log, include_in_schema=False)(rewrite_log_clear)
    app.put("/api/models/hosted-tools/{tool}", include_in_schema=False)(model_hub_hosted_tool_put)
    app.post("/api/models/hosted-tools/{tool}/clear", include_in_schema=False)(model_hub_hosted_tool_clear)
    app.post("/api/models/hosted-tools/web_search/services/{source_id}/retry", include_in_schema=False)(
        model_hub_search_service_retry
    )
    app.post("/api/models/hosted-tools/web_fetch/services/{source_id}/retry", include_in_schema=False)(
        model_hub_fetch_service_retry
    )
    app.post("/api/models/sources/{source_id}/evidence/clear", include_in_schema=False)(
        model_hub_source_evidence_clear
    )
    app.get("/api/models/bots", include_in_schema=False)(model_hub_bots_get)
    app.route("/api/models/agents/<backend>/chains", methods=["GET"])(model_hub_agent_chains_get)
    app.route("/api/models/agents/<backend>/chain", methods=["GET"])(model_hub_agent_chain_get)
    app.route("/api/models/agents/<backend>/chain", methods=["PUT"])(model_hub_agent_chain_put)
    app.route("/api/models/agents/<backend>/chain", methods=["DELETE"])(model_hub_agent_chain_delete)
    app.route("/api/models/agents/<backend>/chain/preview", methods=["POST"])(model_hub_agent_chain_preview)
    app.route("/api/models/agents/<backend>/probe", methods=["POST"])(model_hub_agent_probe_post)
    app.route("/api/models/turns/<turn_id>/provenance", methods=["GET"])(model_hub_turn_provenance_get)
    app.route("/api/models/agents/<backend>/provenance", methods=["GET"])(model_hub_model_provenance_get)
    app.route("/api/models/oauth/start", methods=["POST"])(model_hub_oauth_start)
    app.route("/api/models/oauth/status/<flow_id>", methods=["GET"])(model_hub_oauth_status)
    app.route("/api/models/oauth/submit", methods=["POST"])(model_hub_oauth_submit)
    app.route("/api/models/oauth/cancel", methods=["POST"])(model_hub_oauth_cancel)
    app.route("/api/models/migration/scan", methods=["POST"])(model_hub_migration_scan)
    app.route("/api/models/migration/apply", methods=["POST"])(model_hub_migration_apply)
    app.route("/api/models/runtime/status", methods=["GET"])(model_hub_runtime_status)
    app.route("/api/models/runtime/install", methods=["POST"])(model_hub_runtime_install)
    app.route("/api/models/runtime/start", methods=["POST"])(model_hub_runtime_start)
    app.route("/api/models/runtime/stop", methods=["POST"])(model_hub_runtime_stop)
