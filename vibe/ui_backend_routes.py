"""Backend and dependency HTTP routes extracted from ``vibe.ui_server``."""

from __future__ import annotations

import asyncio

from fastapi import Request as FastAPIRequest

from modules.agents.catalog import (
    AGENT_BACKENDS,
    NATIVE_CLI_BACKENDS,
    supports_runtime_refresh,
)
from vibe.ui_compat import jsonify, request


def _ui_server():
    from vibe import ui_server

    return ui_server


_ALLOWED_BACKENDS = set(AGENT_BACKENDS)

_ALLOWED_DEPENDENCIES = {
    "askill",
    "avault",
    "model-hub-engine",
    "show-runtime",
    "tmux",
}


async def direct_model_visibility(backend: str, starlette_request: FastAPIRequest):
    async def handler():
        from core.handlers.direct_model_menu import set_removed

        payload = request.json
        if not isinstance(payload, dict) or set(payload) != {"model_id", "removed"}:
            return jsonify({"ok": False, "error": "invalid_model_visibility"}), 400
        try:
            await asyncio.to_thread(set_removed, backend, payload["model_id"], payload["removed"])
        except ValueError:
            return jsonify({"ok": False, "error": "invalid_model_visibility"}), 400
        return jsonify({"ok": True})

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def direct_model_menu_read(backend: str, starlette_request: FastAPIRequest):
    """A Direct menu and its restore list (rows the backend offers now that the menu hides), for Settings · Models.

    ``?live=1`` lets OpenCode read its options live, which may start it; otherwise it answers from its cache.
    """

    async def handler():
        from modules.agents.catalog import is_native_cli_backend
        from vibe import api

        if not is_native_cli_backend(backend):
            return jsonify({"ok": False, "error": "invalid_model_visibility"}), 400
        answer = await api.direct_menu_and_removals(backend, live=request.args.get("live") == "1")
        return jsonify(answer), (200 if answer.get("ok") else 502)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def backend_connection(name: str, starlette_request: FastAPIRequest):
    async def handler():
        if name not in _ALLOWED_BACKENDS:
            return jsonify({"ok": False, "error": "unsupported_backend"}), 400
        from vibe import api

        response = jsonify(await api.get_backend_connection(name))
        response.headers["Cache-Control"] = "private, no-store"
        return response

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def backend_runtime(name: str, starlette_request: FastAPIRequest):
    async def handler():
        if name not in NATIVE_CLI_BACKENDS:
            return jsonify({"ok": False, "error": "unsupported_backend"}), 400
        if _ui_server()._trusted_browser_author_key() is None:
            return jsonify({"ok": False, "error": "same_origin_required"}), 403
        from vibe import api

        response = jsonify(await api.get_backend_runtime_async(name, request.args.get("cli_path")))
        response.headers["Cache-Control"] = "private, no-store"
        return response

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


def backend_restart(name):
    """Refresh a backend's runtime state after settings change."""
    if not supports_runtime_refresh(name):
        return jsonify({"ok": False, "message": f"Restart is not supported for backend: {name}"}), 400

    from vibe import api

    metadata = {
        "reason": "manual_backend_restart",
        "source": "ui_route",
        "route": request.path,
        "method": request.method,
        "remote_addr": request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip(),
        "user_agent": (request.headers.get("User-Agent") or "")[:160],
    }
    return jsonify(api.restart_backend(name, metadata=metadata))


def get_dependencies():
    """Status of local tool, package, and managed-runtime dependencies."""
    from vibe import api

    dependency_ids = request.args.getlist("id")
    if not dependency_ids:
        return jsonify(api.dependencies_status())
    if any(dep not in api.DEPENDENCY_IDS for dep in dependency_ids):
        return jsonify({"ok": False, "error": "unknown_dependency"}), 400
    return jsonify(api.dependencies_status(dependency_ids=dependency_ids))


def _engine_control_response(action, job_id=None):
    from core.handlers.model_hub import ModelHubError
    from vibe.model_hub_client import engine_control_sync

    try:
        result = engine_control_sync(action, operation_id=job_id)
    except ModelHubError as exc:
        return jsonify({"ok": False, "error": exc.code, **exc.data,
                        **({"update_state": "waiting_for_controller"} if exc.status == 503 else {})}), exc.status
    return jsonify(result), 200 if action == "job" else 202


def engine_control_request():
    if request.json is not None and request.json != {}:
        return jsonify({"ok": False, "error": "invalid_request"}), 422
    return _engine_control_response(request.path.rsplit("/", 1)[-1])


def engine_policy_request():
    from vibe.model_hub_runtime.controls import set_auto_update

    payload = request.json
    if not isinstance(payload, dict) or set(payload) != {"enabled"} or type(payload["enabled"]) is not bool:
        return jsonify({"ok": False, "error": "invalid_request"}), 422
    return jsonify(set_auto_update(payload["enabled"]))


def dependency_install(dep):
    """Install/repair a required local dependency in a background job."""
    if dep not in _ALLOWED_DEPENDENCIES:
        return jsonify({"ok": False, "message": f"Unknown dependency: {dep}"}), 400

    from vibe import api

    return jsonify(api.start_dependency_install_job(dep))


def dependency_install_status(dep, job_id):
    """Poll a background dependency install job."""
    if dep not in _ALLOWED_DEPENDENCIES:
        return jsonify({"ok": False, "message": f"Unknown dependency: {dep}"}), 400

    from vibe import api

    if dep == "model-hub-engine" and job_id.startswith("engine-"):
        return _engine_control_response("job", job_id)
    result = api.get_agent_install_job(job_id, backend=dep)
    status = 404 if not result.get("ok") and result.get("error") == "job_not_found" else 200
    return jsonify(result), status


def backend_codex_auth_get():
    """Read the user-facing Codex auth state (masked secrets)."""
    from vibe import api

    return jsonify(api.get_codex_auth())


def backend_codex_auth_post():
    """Persist Codex auth and reload the app-server.

    Body: ``{auth_mode: 'oauth'|'api_key', api_key?: string, base_url?: string}``.
    """
    from vibe import api

    payload = request.json or {}
    return jsonify(api.save_codex_auth(payload))


def backend_claude_auth_get():
    """Read the user-facing Claude auth state (masked secrets)."""
    from vibe import api

    return jsonify(api.get_claude_auth())


def backend_claude_auth_post():
    """Persist Claude auth and refresh cached Claude SDK sessions.

    Body: ``{auth_mode: 'oauth'|'api_key', api_key?: string,
    credential_type?: 'api_key'|'auth_token', base_url?: string}``.
    Secrets live in Claude Code's own settings; V2Config records the selected
    mode, and the controller rolls its Claude runtime state after the write.
    """
    from vibe import api

    payload = request.json or {}
    return jsonify(api.save_claude_auth(payload))


async def backend_antigravity_auth_get(starlette_request: FastAPIRequest):
    """Read passive Antigravity auth state via ACP ``session/list``."""
    async def handler():
        from vibe import api

        response = jsonify(await api.get_antigravity_auth_async())
        response.headers["Cache-Control"] = "private, no-store"
        return response

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def backend_antigravity_auth_post(starlette_request: FastAPIRequest):
    """Persist Antigravity auth settings into V2Config without triggering inference."""
    async def handler():
        from vibe import api

        payload = request.json or {}
        return jsonify(await asyncio.to_thread(api.save_antigravity_auth, payload))

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def backend_oauth_web_start(backend: str):
    """Kick off a Settings → Backends OAuth flow for Claude, Codex, or Antigravity.

    Body: ``{force_reset?: bool, auth_mode?: string, auth_method?: string}``.
    Returns ``{flow_id, state, url?, device_code?, awaiting_code?,
    terminal_command?, instructions?}``. The caller polls
    ``GET .../status/<flow_id>`` while the user completes login externally.
    """
    from vibe import api

    payload = request.json or {}
    force_reset = bool(payload.get("force_reset", True))
    raw_auth_method = payload.get("auth_mode") or payload.get("auth_method")
    return jsonify(
        await api.start_oauth_web_async(
            backend,
            force_reset=force_reset,
            auth_method=raw_auth_method if isinstance(raw_auth_method, str) else None,
        )
    )


def backend_oauth_web_status(backend: str, flow_id: str):
    """Poll an in-flight Settings OAuth flow."""
    from vibe import api

    _ = backend  # backend is encoded in the flow itself; path arg kept for symmetry
    return jsonify(api.get_oauth_web_status(flow_id))


async def backend_oauth_web_submit_code(backend: str):
    """Submit the Claude OAuth callback code (Codex device-auth ignores this)."""
    from vibe import api

    _ = backend
    payload = request.json or {}
    flow_id = str(payload.get("flow_id") or "").strip()
    code = str(payload.get("code") or "")
    return jsonify(await api.submit_oauth_web_code_async(flow_id, code))


async def backend_oauth_web_cancel(backend: str):
    """Cancel an in-flight Settings OAuth flow."""
    from vibe import api

    _ = backend
    payload = request.json or {}
    flow_id = str(payload.get("flow_id") or "").strip()
    return jsonify(await api.cancel_oauth_web_async(flow_id))


async def backend_oauth_web_remove(backend: str):
    """Clear stored credentials for a Claude/Codex backend."""
    from vibe import api

    return jsonify(await api.remove_backend_auth_async(backend))


async def claude_oauth_credentials_remove():
    """Clear Claude OAuth credentials without touching API-key auth."""
    from vibe import api

    return jsonify(await api.remove_claude_oauth_credentials_async())


def backend_auth_api_key_remove(backend: str):
    """Clear the stored API key (V2Config + Codex auth.json) without
    touching OAuth credentials. Per-backend symmetry of OpenCode's
    per-provider DELETE."""
    from vibe import api

    return jsonify(api.remove_backend_api_key(backend))


async def backend_auth_test(backend: str):
    """Send an isolated turn through the backend's production Agent transport."""
    from vibe import internal_client

    payload = request.json or {}
    raw_model = payload.get("model")
    model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None
    try:
        result = await internal_client.test_backend_auth(backend, model=model)
    except (internal_client.InternalServerUnavailable, internal_client.InternalServerTimeout) as exc:
        return jsonify({"ok": False, "error": "spawn_failed", "detail": str(exc)})
    return jsonify(result.get("body") or {"ok": False, "error": "test_failed"})


async def backend_opencode_providers():
    """Return the merged OpenCode provider catalog for the Settings UI.

    Fans out to the live OpenCode daemon's ``/provider``, ``/provider/auth``,
    and ``/config/providers`` endpoints and merges them into a list of
    ``{id, name, configured, oauth_available, local, models}``.
    """
    from vibe import api

    return jsonify(await api.get_opencode_providers_async())


async def backend_opencode_custom_provider_post():
    """Create or update a user-defined OpenCode compatible provider."""
    from vibe import api

    payload = request.json or {}
    return jsonify(await api.save_opencode_custom_provider_async(payload))


async def backend_opencode_custom_provider_delete(provider_id: str):
    """Remove one user-defined OpenCode compatible provider."""
    from vibe import api

    return jsonify(await api.delete_opencode_custom_provider_async(provider_id))


async def backend_opencode_provider_oauth_start(provider_id: str):
    """Kick off a Settings → Backends OAuth flow for a single OpenCode provider.

    Body: ``{force_reset?: bool}``. Returns ``{flow_id, state, url?,
    device_code?}``. The status/cancel endpoints are the same generic
    ``/api/backend/opencode/auth/oauth/status/<flow_id>`` etc.
    """
    from vibe import api

    payload = request.json or {}
    force_reset = bool(payload.get("force_reset", True))
    return jsonify(await api.start_oauth_web_async("opencode", force_reset=force_reset, provider_id=provider_id))


async def backend_opencode_provider_auth_post(provider_id: str):
    """Persist an API key for a single OpenCode provider.

    Body: ``{api_key: string}``. avibe writes API keys to
    ``opencode.json`` provider options so provider config and runtime
    invocation share the same source of truth. OpenCode's auth endpoint
    is used only when clearing conflicting auth.json entries.
    """
    from vibe import api

    payload = request.json or {}
    return jsonify(await api.save_opencode_provider_auth_async(provider_id, payload))


async def backend_opencode_provider_auth_delete(provider_id: str):
    """Drop the stored API key for a single OpenCode provider."""
    from vibe import api

    return jsonify(await api.delete_opencode_provider_auth_async(provider_id))


async def backend_opencode_provider_test(provider_id: str):
    """Run a per-provider connectivity probe through OpenCode's HTTP API.

    Body: ``{model?: string}``. The model id is wrapped server-side
    into the ``{providerID, modelID}`` shape OpenCode expects.
    """
    from vibe import api

    payload = request.json or {}
    raw_model = payload.get("model")
    model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None
    return jsonify(await api.test_opencode_provider_async(provider_id, model=model))


def backend_opencode_default_provider():
    """Persist the user's default OpenCode provider into V2Config.

    Body: ``{provider_id: string}``. No daemon contact — the default
    is consulted at session-routing time, not by OpenCode itself.
    """
    from vibe import api

    payload = request.json or {}
    return jsonify(api.set_opencode_default_provider(payload))


async def backend_opencode_provider_model_post(provider_id: str):
    """Add or update one user-managed model for an OpenCode provider."""
    from vibe import api

    payload = request.json or {}
    return jsonify(await api.save_opencode_provider_model_async(provider_id, payload))


async def backend_opencode_provider_model_delete(provider_id: str, model_id: str):
    """Remove one user-managed model for an OpenCode provider."""
    from vibe import api

    return jsonify(await api.delete_opencode_provider_model_async(provider_id, model_id))


def register_backend_routes(app) -> None:
    app.put("/api/backend/{backend}/models/visibility", include_in_schema=False)(direct_model_visibility)
    app.get("/api/backend/{backend}/models/visibility", include_in_schema=False)(direct_model_menu_read)
    app.get("/api/backend/{name}/connection", include_in_schema=False)(backend_connection)
    app.get("/api/backend/{name}/runtime", include_in_schema=False)(backend_runtime)
    app.route("/api/backend/<name>/restart", methods=["POST"])(backend_restart)

    app.route("/api/dependencies")(get_dependencies)
    app.route("/api/dependencies/model-hub-engine/update", methods=["POST"])(engine_control_request)
    app.route("/api/dependencies/model-hub-engine/check", methods=["POST"])(engine_control_request)
    app.route("/api/dependencies/model-hub-engine/auto-update", methods=["POST"])(engine_policy_request)
    app.route("/api/dependencies/<dep>/install", methods=["POST"])(dependency_install)
    app.route("/api/dependencies/<dep>/install/<job_id>", methods=["GET"])(dependency_install_status)

    app.route("/api/backend/codex/auth", methods=["GET"])(backend_codex_auth_get)
    app.route("/api/backend/codex/auth", methods=["POST"])(backend_codex_auth_post)
    app.route("/api/backend/claude/auth", methods=["GET"])(backend_claude_auth_get)
    app.route("/api/backend/claude/auth", methods=["POST"])(backend_claude_auth_post)
    app.get("/api/backend/antigravity/auth", include_in_schema=False)(backend_antigravity_auth_get)
    app.post("/api/backend/antigravity/auth", include_in_schema=False)(backend_antigravity_auth_post)
    app.route("/api/backend/<backend>/auth/oauth/start", methods=["POST"])(backend_oauth_web_start)
    app.route("/api/backend/<backend>/auth/oauth/status/<flow_id>", methods=["GET"])(backend_oauth_web_status)
    app.route("/api/backend/<backend>/auth/oauth/submit-code", methods=["POST"])(backend_oauth_web_submit_code)
    app.route("/api/backend/<backend>/auth/oauth/cancel", methods=["POST"])(backend_oauth_web_cancel)
    app.route("/api/backend/<backend>/auth/oauth/remove", methods=["POST"])(backend_oauth_web_remove)
    app.route("/api/backend/claude/auth/oauth/credentials/remove", methods=["POST"])(claude_oauth_credentials_remove)
    app.route("/api/backend/<backend>/auth/api-key/remove", methods=["POST"])(backend_auth_api_key_remove)
    app.route("/api/backend/<backend>/auth/test", methods=["POST"])(backend_auth_test)

    app.route("/api/backend/opencode/providers", methods=["GET"])(backend_opencode_providers)
    app.route("/api/backend/opencode/custom-provider", methods=["POST"])(backend_opencode_custom_provider_post)
    app.route("/api/backend/opencode/custom-provider/<provider_id>", methods=["DELETE"])(
        backend_opencode_custom_provider_delete
    )
    app.route(
        "/api/backend/opencode/provider/<provider_id>/auth/oauth/start",
        methods=["POST"],
    )(backend_opencode_provider_oauth_start)
    app.route("/api/backend/opencode/provider/<provider_id>/auth", methods=["POST"])(
        backend_opencode_provider_auth_post
    )
    app.route("/api/backend/opencode/provider/<provider_id>/auth", methods=["DELETE"])(
        backend_opencode_provider_auth_delete
    )
    app.route("/api/backend/opencode/provider/<provider_id>/test", methods=["POST"])(backend_opencode_provider_test)
    app.route("/api/backend/opencode/default-provider", methods=["POST"])(backend_opencode_default_provider)
    app.route("/api/backend/opencode/provider/<provider_id>/models", methods=["POST"])(
        backend_opencode_provider_model_post
    )
    app.route("/api/backend/opencode/provider/<provider_id>/models/<path:model_id>", methods=["DELETE"])(
        backend_opencode_provider_model_delete
    )
