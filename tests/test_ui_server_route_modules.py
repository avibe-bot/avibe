"""Contract tests for route modules extracted out of ``vibe.ui_server``.

Protects:
1. Exact path/method/endpoint-name inventory across all 8 extracted route modules
   (Model Hub, Workspace, Files, Harness, Backend/Dependencies, Agents/Bots,
   Web Push/Dock/Storage, ASR/Lark), with zero duplicates and strict
   registration before the SPA catch-all ``/{path:path}``.
2. ``Cache-Control: private, no-store`` middleware enforcement on extracted routes.
3. ``405`` vs ``404`` handling for known vs unknown ``/api/*`` paths.
4. Dynamic ``vibe.ui_server`` monkeypatch seam compatibility across all 8 modules.
5. Standalone cold-import safety (zero circular import failures).
"""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys

import pytest
from starlette.responses import JSONResponse

from tests.ui_server_test_helpers import csrf_headers
from vibe import (
    ui_harness_routes,
    ui_server,
    ui_web_push_routes,
    ui_workspace_routes,
)


EXPECTED_MODEL_HUB_ROUTES = {
    ("GET", "/api/models/sources"),
    ("POST", "/api/models/sources/observe"),
    ("POST", "/api/models/sources"),
    ("PATCH", "/api/models/sources/{source_id}"),
    ("POST", "/api/models/sources/{source_id}/probe"),
    ("PUT", "/api/models/sources/{source_id}/credential"),
    ("POST", "/api/models/sources/{source_id}/reenable"),
    ("POST", "/api/models/sources/{source_id}/reauth"),
    ("DELETE", "/api/models/sources/{source_id}"),
    ("POST", "/api/models/sources/{source_id}/refresh"),
    ("GET", "/api/models/agents"),
    ("GET", "/api/models/agents/{backend}/sources"),
    ("PUT", "/api/models/agents/{backend}/sources"),
    ("POST", "/api/models/agents/{backend}/chains/reorder"),
    ("PATCH", "/api/models/agents/{backend}/mode"),
    ("GET", "/api/models/agents/{backend}/models"),
    ("PUT", "/api/models/agents/{backend}/models"),
    ("GET", "/api/models/agents/{backend}/models/candidates"),
    ("GET", "/api/models/catalog/models-dev"),
    ("POST", "/api/models/sources/{source_id}/models"),
    ("PATCH", "/api/models/sources/{source_id}/models/{model_id:path}"),
    ("DELETE", "/api/models/sources/{source_id}/models/{model_id:path}"),
    ("GET", "/api/models/events"),
    ("GET", "/api/models/usage"),
    ("GET", "/api/models/quota"),
    ("POST", "/api/models/quota/refresh"),
    ("GET", "/api/models/balance"),
    ("POST", "/api/models/balance/refresh"),
    ("POST", "/api/models/sources/{source_id}/reset-cards/use"),
    ("GET", "/api/models/hosted-tools"),
    ("GET", "/api/settings/experimental/source-filter"),
    ("PUT", "/api/settings/experimental/source-filter"),
    ("GET", "/api/settings/experimental/source-filter/sessions"),
    ("GET", "/api/settings/experimental/source-filter/log"),
    ("GET", "/api/settings/experimental/source-filter/log/by-call"),
    ("GET", "/api/settings/experimental/source-filter/log/{entry_id}"),
    ("DELETE", "/api/settings/experimental/source-filter/log/{entry_id}"),
    ("DELETE", "/api/settings/experimental/source-filter/log"),
    ("PUT", "/api/models/hosted-tools/{tool}"),
    ("POST", "/api/models/hosted-tools/{tool}/clear"),
    ("POST", "/api/models/hosted-tools/web_search/services/{source_id}/retry"),
    ("POST", "/api/models/hosted-tools/web_fetch/services/{source_id}/retry"),
    ("POST", "/api/models/sources/{source_id}/evidence/clear"),
    ("GET", "/api/models/agents/{backend}/chains"),
    ("GET", "/api/models/agents/{backend}/chain"),
    ("PUT", "/api/models/agents/{backend}/chain"),
    ("DELETE", "/api/models/agents/{backend}/chain"),
    ("POST", "/api/models/agents/{backend}/chain/preview"),
    ("POST", "/api/models/agents/{backend}/probe"),
    ("GET", "/api/models/turns/{turn_id}/provenance"),
    ("GET", "/api/models/agents/{backend}/provenance"),
    ("POST", "/api/models/oauth/start"),
    ("GET", "/api/models/oauth/status/{flow_id}"),
    ("POST", "/api/models/oauth/submit"),
    ("POST", "/api/models/oauth/cancel"),
    ("POST", "/api/models/migration/scan"),
    ("POST", "/api/models/migration/apply"),
    ("GET", "/api/models/runtime/status"),
    ("POST", "/api/models/runtime/install"),
    ("POST", "/api/models/runtime/start"),
    ("POST", "/api/models/runtime/stop"),
}

EXPECTED_WORKSPACE_ROUTES = {
    ("GET", "/api/projects"),
    ("POST", "/api/projects"),
    ("PUT", "/api/projects/order"),
    ("GET", "/api/projects/{project_id}"),
    ("PATCH", "/api/projects/{project_id}"),
    ("DELETE", "/api/projects/{project_id}"),
    ("GET", "/api/projects/{project_id}/agents-md"),
    ("PUT", "/api/projects/{project_id}/agents-md"),
    ("GET", "/api/mcp"),
    ("POST", "/api/mcp"),
    ("POST", "/api/mcp/discover"),
    ("GET", "/api/mcp/{name}"),
    ("POST", "/api/mcp/{name}/refresh"),
    ("DELETE", "/api/mcp/{name}"),
    ("POST", "/api/mcp/{name}/approve"),
    ("POST", "/api/mcp/{name}/configure"),
    ("GET", "/api/mcp/{name}/oauth/start"),
    ("GET", "/api/mcp/oauth/callback"),
    ("POST", "/api/mcp/{name}/oauth/complete"),
    ("POST", "/api/mcp/{name}/oauth/logout"),
    ("GET", "/api/skills"),
    ("POST", "/api/skills/preview"),
    ("POST", "/api/skills"),
    ("DELETE", "/api/skills/{name}"),
    ("GET", "/api/skills/find"),
    ("GET", "/api/skills/check"),
    ("POST", "/api/skills/update"),
    ("POST", "/api/skills/upload"),
}

EXPECTED_FILES_ROUTES = {
    ("GET", "/api/files/list"),
    ("GET", "/api/files/meta"),
    ("GET", "/api/files/content"),
    ("PUT", "/api/files/write"),
    ("POST", "/api/files/upload"),
    ("POST", "/api/files/mkdir"),
    ("POST", "/api/files/rename"),
    ("POST", "/api/files/move"),
    ("POST", "/api/files/copy"),
    ("POST", "/api/files/delete"),
    ("POST", "/api/files/delete/undo"),
    ("GET", "/api/files/search"),
    ("GET", "/api/files/search_names"),
    ("POST", "/api/files/search/replace"),
    ("POST", "/api/files/search/undo"),
}

EXPECTED_HARNESS_ROUTES = {
    ("GET", "/api/harness/counts"),
    ("GET", "/api/harness/tasks"),
    ("GET", "/api/harness/tasks/{task_id}"),
    ("PATCH", "/api/harness/tasks/{task_id}"),
    ("DELETE", "/api/harness/tasks/{task_id}"),
    ("GET", "/api/harness/watches"),
    ("GET", "/api/harness/watches/{watch_id}"),
    ("PATCH", "/api/harness/watches/{watch_id}"),
    ("DELETE", "/api/harness/watches/{watch_id}"),
    ("GET", "/api/harness/runs"),
    ("GET", "/api/harness/bootstrap"),
    ("GET", "/api/harness/runs/{run_id}"),
}

EXPECTED_BACKEND_ROUTES = {
    ("PUT", "/api/backend/{backend}/models/visibility"),
    ("GET", "/api/backend/{backend}/models/visibility"),
    ("GET", "/api/backend/{name}/connection"),
    ("GET", "/api/backend/{name}/runtime"),
    ("POST", "/api/backend/{name}/restart"),
    ("GET", "/api/dependencies"),
    ("POST", "/api/dependencies/model-hub-engine/update"),
    ("POST", "/api/dependencies/model-hub-engine/check"),
    ("POST", "/api/dependencies/model-hub-engine/auto-update"),
    ("POST", "/api/dependencies/{dep}/install"),
    ("GET", "/api/dependencies/{dep}/install/{job_id}"),
    ("GET", "/api/backend/codex/auth"),
    ("POST", "/api/backend/codex/auth"),
    ("GET", "/api/backend/claude/auth"),
    ("POST", "/api/backend/claude/auth"),
    ("GET", "/api/backend/antigravity/auth"),
    ("POST", "/api/backend/antigravity/auth"),
    ("POST", "/api/backend/{backend}/auth/oauth/start"),
    ("GET", "/api/backend/{backend}/auth/oauth/status/{flow_id}"),
    ("POST", "/api/backend/{backend}/auth/oauth/submit-code"),
    ("POST", "/api/backend/{backend}/auth/oauth/cancel"),
    ("POST", "/api/backend/{backend}/auth/oauth/remove"),
    ("POST", "/api/backend/claude/auth/oauth/credentials/remove"),
    ("POST", "/api/backend/{backend}/auth/api-key/remove"),
    ("POST", "/api/backend/{backend}/auth/test"),
    ("GET", "/api/backend/opencode/providers"),
    ("POST", "/api/backend/opencode/custom-provider"),
    ("DELETE", "/api/backend/opencode/custom-provider/{provider_id}"),
    ("POST", "/api/backend/opencode/provider/{provider_id}/auth/oauth/start"),
    ("POST", "/api/backend/opencode/provider/{provider_id}/auth"),
    ("DELETE", "/api/backend/opencode/provider/{provider_id}/auth"),
    ("POST", "/api/backend/opencode/provider/{provider_id}/test"),
    ("POST", "/api/backend/opencode/default-provider"),
    ("POST", "/api/backend/opencode/provider/{provider_id}/models"),
    ("DELETE", "/api/backend/opencode/provider/{provider_id}/models/{model_id:path}"),
}

EXPECTED_AGENTS_BOTS_ROUTES = {
    ("GET", "/api/agents"),
    ("GET", "/api/agents/{name}"),
    ("POST", "/api/agents"),
    ("POST", "/api/agents/import"),
    ("POST", "/api/agents/default"),
    ("PATCH", "/api/agents/{name}"),
    ("DELETE", "/api/agents/{name}"),
    ("GET", "/api/bots"),
    ("POST", "/api/bots"),
    ("POST", "/api/bots/set"),
    ("POST", "/api/bots/handle-suggestion"),
    ("PATCH", "/api/bots/{handle}"),
    ("DELETE", "/api/bots/{handle}"),
    ("PUT", "/api/bots/{handle}/avatar"),
    ("GET", "/api/bots/{handle}/avatar"),
}

EXPECTED_WEB_PUSH_ROUTES = {
    ("GET", "/api/dock"),
    ("POST", "/api/dock/pins"),
    ("DELETE", "/api/dock/pins/{session_id}"),
    ("PUT", "/api/dock/order"),
    ("GET", "/api/web-push/status"),
    ("POST", "/api/web-push/status"),
    ("GET", "/api/web-push/live-activities/turn"),
    ("GET", "/api/web-push/live-activities/{activity_id}"),
    ("PUT", "/api/web-push/live-activities/{activity_id}"),
    ("DELETE", "/api/web-push/live-activities/{activity_id}"),
    ("GET", "/api/web-push/vapid-public-key"),
    ("POST", "/api/web-push/subscriptions"),
    ("DELETE", "/api/web-push/subscriptions"),
    ("POST", "/api/web-push/test"),
    ("GET", "/api/storage/slim"),
    ("POST", "/api/storage/slim/online"),
    ("POST", "/api/storage/slim/cancel"),
    ("POST", "/api/storage/slim/compact"),
}

EXPECTED_ASR_ROUTES = {
    ("POST", "/api/lark/auth_test"),
    ("POST", "/api/lark/chats"),
    ("POST", "/api/lark/temp_ws/start"),
    ("POST", "/api/lark/temp_ws/stop"),
    ("POST", "/api/asr/transcribe"),
    ("POST", "/api/asr/telemetry"),
    ("GET", "/api/asr/status"),
    ("PUT", "/api/asr/consent"),
}

EXPECTED_MEDIA_PREVIEW_ROUTES = {
    ("GET", "/api/media/{token}/thumb"),
    ("GET", "/api/media/{token}/preview"),
}

ALL_EXTRACTED_ROUTES = (
    EXPECTED_MODEL_HUB_ROUTES
    | EXPECTED_WORKSPACE_ROUTES
    | EXPECTED_FILES_ROUTES
    | EXPECTED_HARNESS_ROUTES
    | EXPECTED_BACKEND_ROUTES
    | EXPECTED_AGENTS_BOTS_ROUTES
    | EXPECTED_WEB_PUSH_ROUTES
    | EXPECTED_ASR_ROUTES
    | EXPECTED_MEDIA_PREVIEW_ROUTES
)


def _registered_method_path_pairs() -> list[tuple[int, str, str, str]]:
    rows: list[tuple[int, str, str, str]] = []
    for index, route in enumerate(ui_server.app.routes):
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None) or set()
        endpoint = getattr(route, "endpoint", None)
        endpoint_name = getattr(endpoint, "__name__", "")
        if not path:
            continue
        for method in sorted(methods):
            rows.append((index, method, path, endpoint_name))
    return rows


def test_extracted_route_modules_registered_completely_without_duplicates_before_spa():
    rows = _registered_method_path_pairs()
    api_counts = Counter((method, path) for _idx, method, path, _ep in rows if path.startswith("/api/"))
    api_duplicates = {pair: count for pair, count in api_counts.items() if count > 1}
    assert not api_duplicates, f"Duplicate /api/* (method, path) routes registered: {api_duplicates}"

    registered_pairs = set(api_counts)
    missing = ALL_EXTRACTED_ROUTES - registered_pairs
    assert not missing, f"Missing extracted routes: {sorted(missing)}"
    assert len(EXPECTED_MODEL_HUB_ROUTES) == 61
    assert len(EXPECTED_WORKSPACE_ROUTES) == 28
    assert len(EXPECTED_FILES_ROUTES) == 15
    assert len(EXPECTED_HARNESS_ROUTES) == 12
    assert len(EXPECTED_BACKEND_ROUTES) == 35
    assert len(EXPECTED_AGENTS_BOTS_ROUTES) == 15
    assert len(EXPECTED_WEB_PUSH_ROUTES) == 18
    assert len(EXPECTED_ASR_ROUTES) == 8
    assert len(EXPECTED_MEDIA_PREVIEW_ROUTES) == 2
    assert len(ALL_EXTRACTED_ROUTES) == 194

    spa_indices = [idx for idx, _m, path, _ep in rows if path == "/{path:path}"]
    assert spa_indices, "SPA catch-all route /{path:path} must exist"
    first_spa_idx = min(spa_indices)
    after_spa = [
        (method, path)
        for idx, method, path, _ep in rows
        if (method, path) in ALL_EXTRACTED_ROUTES and idx >= first_spa_idx
    ]
    assert not after_spa, f"Extracted routes registered after SPA catch-all: {after_spa}"

    endpoint_names = {(method, path): ep for _idx, method, path, ep in rows}
    assert endpoint_names[("GET", "/api/models/usage")] == "model_hub_usage_get"
    assert endpoint_names[("GET", "/api/models/sources")] == "model_hub_sources_get_compat_endpoint"
    assert endpoint_names[("GET", "/api/files/list")] == "files_list"
    assert endpoint_names[("GET", "/api/mcp")] == "mcp_list"
    assert endpoint_names[("GET", "/api/harness/counts")] == "harness_counts_compat_endpoint"
    assert endpoint_names[("GET", "/api/backend/{name}/connection")] == "backend_connection"
    assert endpoint_names[("GET", "/api/dependencies")] == "get_dependencies_compat_endpoint"
    assert endpoint_names[("GET", "/api/agents")] == "vibe_agents_get_compat_endpoint"
    assert endpoint_names[("PUT", "/api/bots/{handle}/avatar")] == "bots_avatar_upload"
    assert endpoint_names[("GET", "/api/dock")] == "dock_get_compat_endpoint"
    assert endpoint_names[("GET", "/api/web-push/status")] == "web_push_status_compat_endpoint"
    assert endpoint_names[("GET", "/api/storage/slim")] == "storage_slim_status"
    assert endpoint_names[("POST", "/api/asr/transcribe")] == "asr_transcribe_compat_endpoint"
    assert endpoint_names[("POST", "/api/lark/auth_test")] == "lark_auth_test_compat_endpoint"
    assert endpoint_names[("GET", "/api/media/{token}/thumb")] == "media_thumb_get"
    assert endpoint_names[("GET", "/api/media/{token}/preview")] == "media_preview_get"


@pytest.mark.parametrize(
    ("method", "path", "expected_status"),
    [
        ("DELETE", "/api/models/events", 405),
        ("DELETE", "/api/files/list", 405),
        ("POST", "/api/harness/counts", 405),
        ("PUT", "/api/skills/find", 405),
        ("DELETE", "/api/dependencies", 405),
        ("DELETE", "/api/dock", 405),
        ("DELETE", "/api/storage/slim", 405),
        ("DELETE", "/api/asr/status", 405),
        ("DELETE", "/api/lark/auth_test", 405),
        ("DELETE", "/api/bots", 405),
        ("DELETE", "/api/media/example/thumb", 405),
        ("DELETE", "/api/media/example/preview", 405),
        ("GET", "/api/models/__unknown_route__", 404),
        ("POST", "/api/models/__unknown_route__", 404),
        ("GET", "/api/files/__unknown_route__", 404),
        ("POST", "/api/files/__unknown_route__", 404),
        ("GET", "/api/harness/__unknown_route__", 404),
        ("POST", "/api/harness/__unknown_route__", 404),
        ("GET", "/api/mcp/__unknown__/extra/segment", 404),
        ("GET", "/api/backend/__unknown__/extra/segment", 404),
        ("GET", "/api/dependencies/__unknown__", 404),
        ("GET", "/api/web-push/__unknown__", 404),
        ("GET", "/api/dock/__unknown__", 404),
        ("GET", "/api/storage/__unknown__", 404),
        ("GET", "/api/asr/__unknown__", 404),
        ("GET", "/api/lark/__unknown__", 404),
    ],
)
def test_extracted_domains_preserve_405_vs_404_and_api_cache_control(method: str, path: str, expected_status: int):
    client = ui_server.app.test_client()
    headers = csrf_headers(client) if method != "GET" else {}
    response = client.request(method, path, headers=headers)
    assert response.status_code == expected_status
    assert response.headers.get("cache-control") == "private, no-store"
    if expected_status == 404:
        assert response.get_json() == {"error": "not_found"}


def test_model_hub_monkeypatch_seams_work_via_ui_server(monkeypatch):
    class _FakeModelHub:
        def list_sources(self):
            return [{"id": "src-test"}]

        async def usage_summary(self, *, days: int):
            return {"days": days}

    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: _FakeModelHub())

    client = ui_server.app.test_client()
    sources_resp = client.get("/api/models/sources")
    assert sources_resp.status_code == 200
    assert sources_resp.headers.get("cache-control") == "private, no-store"
    assert sources_resp.get_json()["sources"] == [{"id": "src-test"}]

    usage_resp = client.get("/api/models/usage?days=3")
    assert usage_resp.status_code == 200
    assert usage_resp.headers.get("cache-control") == "private, no-store"
    assert usage_resp.get_json()["usage"] == {"days": 3}


def test_workspace_monkeypatch_seams_work_via_ui_server(monkeypatch):
    assert ui_server._ProjectNoFolder is ui_workspace_routes._ProjectNoFolder
    monkeypatch.setattr(ui_server, "_resolve_project_dir", lambda pid: (_ for _ in ()).throw(ui_server._ProjectNoFolder(pid)))

    client = ui_server.app.test_client()
    response = client.get("/api/projects/proj_missing_folder/agents-md")
    assert response.status_code == 400
    assert response.headers.get("cache-control") == "private, no-store"
    assert response.get_json()["error"]["code"] == "project_no_folder"


def test_files_native_dispatch_monkeypatch_seam_works_via_ui_server(monkeypatch):
    seen: list[str] = []

    async def fake_dispatch(starlette_request, _handler):
        seen.append(starlette_request.url.path)
        return JSONResponse({"ok": True, "entries": []})

    monkeypatch.setattr(ui_server, "_dispatch_native_ui_request", fake_dispatch)

    client = ui_server.app.test_client()
    response = client.get("/api/files/list")
    assert response.status_code == 200
    assert response.headers.get("cache-control") == "private, no-store"
    assert response.get_json() == {"ok": True, "entries": []}
    assert seen == ["/api/files/list"]


def test_harness_monkeypatch_seams_and_shared_inodes_work_via_ui_server(monkeypatch):
    assert ui_server._HARNESS_READ_READY_LOCK is ui_harness_routes._HARNESS_READ_READY_LOCK
    assert ui_server._HARNESS_READ_READY_INODES is ui_harness_routes._HARNESS_READ_READY_INODES

    class _FakeHarnessStore:
        def count_scheduled_tasks(self):
            return {"total": 2, "enabled": 2, "paused": 0}

        def count_watches(self):
            return {"total": 1, "enabled": 1, "paused": 0}

        def count_runs_by_status(self):
            return {"all": 5, "running": 1, "succeeded": 4, "failed": 0}

    @contextmanager
    def fake_store(*, read_only: bool = False):
        assert read_only is True
        yield _FakeHarnessStore()

    monkeypatch.setattr(ui_server, "_harness_store", fake_store)

    client = ui_server.app.test_client()
    response = client.get("/api/harness/counts")
    assert response.status_code == 200
    assert response.headers.get("cache-control") == "private, no-store"
    assert response.get_json() == {
        "tasks": {"total": 2, "enabled": 2, "paused": 0},
        "watches": {"total": 1, "enabled": 1, "paused": 0},
        "runs": {"all": 5, "running": 1, "succeeded": 4, "failed": 0},
    }


def test_backend_routes_monkeypatch_seams_work_via_ui_server(monkeypatch):
    seen: list[str] = []

    async def fake_dispatch(starlette_request, _handler):
        seen.append(starlette_request.url.path)
        return JSONResponse({"ok": True, "stub": True})

    monkeypatch.setattr(ui_server, "_dispatch_native_ui_request", fake_dispatch)

    client = ui_server.app.test_client()
    response = client.get("/api/backend/vibey/connection")
    assert response.status_code == 200
    assert response.headers.get("cache-control") == "private, no-store"
    assert response.get_json() == {"ok": True, "stub": True}
    assert seen == ["/api/backend/vibey/connection"]


def test_backend_runtime_trusted_author_seam_works_via_ui_server(monkeypatch):
    monkeypatch.setattr(ui_server, "_trusted_browser_author_key", lambda: None)

    client = ui_server.app.test_client()
    response = client.get("/api/backend/claude/runtime")
    assert response.status_code == 403
    assert response.headers.get("cache-control") == "private, no-store"
    assert response.get_json() == {"ok": False, "error": "same_origin_required"}


def test_agents_and_bots_monkeypatch_seams_work_via_ui_server(monkeypatch):
    monkeypatch.setattr(
        ui_server,
        "_bot_manager_context",
        lambda: (_ for _ in ()).throw(PermissionError("a manager required")),
    )

    client = ui_server.app.test_client()
    response = client.post("/api/bots", json={"display_name": "Helper"}, headers=csrf_headers(client))
    assert response.status_code == 403
    assert response.headers.get("cache-control") == "private, no-store"
    assert response.get_json() == {
        "ok": False,
        "error": "instance_access_forbidden",
        "required_role": "member",
    }

    seen: list[str] = []

    async def fake_dispatch(starlette_request, _handler):
        seen.append(starlette_request.url.path)
        return JSONResponse({"ok": True})

    monkeypatch.setattr(ui_server, "_dispatch_native_ui_request", fake_dispatch)
    upload = client.put("/api/bots/main/avatar", content=b"png", headers=csrf_headers(client))
    assert upload.status_code == 200
    assert upload.headers.get("cache-control") == "private, no-store"
    assert seen == ["/api/bots/main/avatar"]


def test_web_push_dock_storage_monkeypatch_seams_work_via_ui_server(monkeypatch):
    assert ui_server._dock_error_response is ui_web_push_routes._dock_error_response
    assert ui_server._local_push_registration_state is ui_web_push_routes._local_push_registration_state
    assert ui_server._live_activity_http is ui_web_push_routes._live_activity_http
    assert ui_server._get_storage_slim_status is ui_web_push_routes._get_storage_slim_status
    assert ui_server._scan_storage_slim_snapshot is ui_web_push_routes._scan_storage_slim_snapshot
    assert ui_server._invalidate_storage_slim_cache_locked is ui_web_push_routes._invalidate_storage_slim_cache_locked
    assert ui_server._default_storage_online_job is ui_web_push_routes._default_storage_online_job
    assert ui_server.drain_storage_slimming_on_shutdown is ui_web_push_routes.drain_storage_slimming_on_shutdown

    async def fake_live_activity(operation: str, activity_id: str = ""):
        return ui_server.jsonify({"ok": True, "op": operation, "activity_id": activity_id})

    monkeypatch.setattr(ui_server, "_live_activity_http", fake_live_activity)
    monkeypatch.setattr(
        ui_server,
        "_get_storage_slim_status",
        lambda *, force_refresh=False, lang="en": {"ok": True, "state": "healthy", "refresh": force_refresh, "lang": lang},
    )

    client = ui_server.app.test_client()
    turn_resp = client.get("/api/web-push/live-activities/turn")
    assert turn_resp.status_code == 200
    assert turn_resp.headers.get("cache-control") == "private, no-store"
    assert turn_resp.get_json() == {"ok": True, "op": "turn", "activity_id": ""}

    slim_resp = client.get("/api/storage/slim?refresh=1")
    assert slim_resp.status_code == 200
    assert slim_resp.headers.get("cache-control") == "private, no-store"
    assert slim_resp.get_json()["state"] == "healthy"
    assert slim_resp.get_json()["refresh"] is True


def test_asr_routes_monkeypatch_seams_work_via_ui_server(monkeypatch):
    monkeypatch.setattr(ui_server, "_voice_consent_user_key", lambda: None)

    client = ui_server.app.test_client()
    response = client.put("/api/asr/consent", json={"choice": "granted"}, headers=csrf_headers(client))
    assert response.status_code == 401
    assert response.headers.get("cache-control") == "private, no-store"
    assert response.get_json() == {"ok": False, "error": "remote_access_login_required"}


@pytest.mark.parametrize(
    "module_name",
    [
        "vibe.ui_server",
        "vibe.ui_backend_routes",
        "vibe.ui_agents_bots_routes",
        "vibe.ui_web_push_routes",
        "vibe.ui_asr_routes",
        "vibe.ui_chat_open_routes",
        "vibe.ui_media_preview_routes",
    ],
)
def test_extracted_route_modules_cold_import_without_circular_errors(module_name: str):
    repo_root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-c", f"import {module_name}"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"Failed cold import of {module_name}:\n{result.stderr}"
