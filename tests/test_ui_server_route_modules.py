"""Contract tests for route modules extracted out of ``vibe.ui_server``.

Protects:
1. Exact path/method/endpoint-name inventory across the 4 extracted route modules
   (Model Hub, Workspace, Files, Harness), with zero duplicates and strict
   registration before the SPA catch-all ``/{path:path}``.
2. ``Cache-Control: private, no-store`` middleware enforcement on extracted routes.
3. ``405`` vs ``404`` handling for known vs unknown ``/api/*`` paths.
4. Dynamic ``vibe.ui_server`` monkeypatch seam compatibility across all 4 modules.
"""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager

import pytest
from starlette.responses import JSONResponse

from tests.ui_server_test_helpers import csrf_headers
from vibe import ui_harness_routes, ui_server, ui_workspace_routes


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
    ("POST", "/api/models/sources/{source_id}/reset-cards/use"),
    ("GET", "/api/models/hosted-tools"),
    ("GET", "/api/settings/experimental/source-filter"),
    ("PUT", "/api/settings/experimental/source-filter"),
    ("GET", "/api/settings/experimental/source-filter/sessions"),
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

ALL_EXTRACTED_ROUTES = (
    EXPECTED_MODEL_HUB_ROUTES
    | EXPECTED_WORKSPACE_ROUTES
    | EXPECTED_FILES_ROUTES
    | EXPECTED_HARNESS_ROUTES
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
    assert len(EXPECTED_MODEL_HUB_ROUTES) == 54
    assert len(EXPECTED_WORKSPACE_ROUTES) == 28
    assert len(EXPECTED_FILES_ROUTES) == 15
    assert len(EXPECTED_HARNESS_ROUTES) == 12
    assert len(ALL_EXTRACTED_ROUTES) == 109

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


@pytest.mark.parametrize(
    ("method", "path", "expected_status"),
    [
        ("DELETE", "/api/models/events", 405),
        ("DELETE", "/api/files/list", 405),
        ("POST", "/api/harness/counts", 405),
        ("PUT", "/api/skills/find", 405),
        ("GET", "/api/models/__unknown_route__", 404),
        ("POST", "/api/models/__unknown_route__", 404),
        ("GET", "/api/files/__unknown_route__", 404),
        ("POST", "/api/files/__unknown_route__", 404),
        ("GET", "/api/harness/__unknown_route__", 404),
        ("POST", "/api/harness/__unknown_route__", 404),
        ("GET", "/api/mcp/__unknown__/extra/segment", 404),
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
