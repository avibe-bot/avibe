"""Request work that should not scale with hook count or repeat on a warm bootstrap."""

import asyncio
import copy
import sqlite3
import threading
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event
from starlette.requests import Request

from config import paths
from config.v2_config import V2Config
from core.vibe_agents import VibeAgentStore
from storage import agent_session_rows, state_switches
from storage.db import get_cached_sqlite_engine
from tests.test_ui_project_access import REMOTE_ORIGIN, _save_config, _setup_state
from vibe import internal_client, ui_compat, ui_server


@pytest.mark.asyncio
async def test_native_request_hooks_keep_context_headers_and_error_status(monkeypatch):
    _save_config()
    hops = []
    run = ui_compat.run_in_threadpool

    async def record(fn, *args, **kwargs):
        hops.append(fn.__name__)
        return await run(fn, *args, **kwargs)

    monkeypatch.setattr(ui_compat, "run_in_threadpool", record)
    path = "/api/remote-access/claims"
    scope = ui_compat._build_scope("GET", f"http://localhost{path}", {})
    scope["client"] = ("127.0.0.1", 50000)
    incoming = Request(scope)

    async def fail():
        assert ui_server.g.authorization_context.is_instance_owner
        incoming.state.public_show_representation_varies = True
        incoming.state.public_show_representation_varies_cookie = True
        ui_server.g.remote_request_via = "direct"
        raise RuntimeError("test failure")

    response = await ui_server.app.dispatch_native_request(incoming, fail, parse_json=False)
    assert response.status_code == 500
    headers = response.headers
    assert headers["cache-control"] == "no-store"
    assert headers["referrer-policy"] == "no-referrer"
    assert headers["x-avibe-via"] == "direct"
    assert headers["vary"] == "Accept, Sec-Fetch-Dest, Sec-Fetch-Mode, User-Agent, Cookie"
    assert headers["server-timing"] == f"app;dur={headers['x-vibe-request-ms']}"
    assert float(headers["x-vibe-request-ms"]) >= 0
    assert "SameSite=Strict" in headers["set-cookie"]
    assert len(hops) <= 6, hops  # five blocking hooks plus the exception handler


def test_cookie_guard_reads_current_network_without_copying_config(monkeypatch):
    config = _save_config()
    client = ui_server.app.test_client()
    copies = []
    original = copy.deepcopy

    def observe(obj, *args, **kwargs):
        if isinstance(obj, V2Config):
            copies.append(True)
        return original(obj, *args, **kwargs)

    monkeypatch.setattr(copy, "deepcopy", observe)
    response = client.get("/api/csrf-token", base_url="http://localhost")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    url = "/api/sessions/missing/bootstrap"
    response = client.get(url, base_url=REMOTE_ORIGIN)
    assert response.status_code == 401 and response.get_json()["error"] == "remote_access_login_required"
    assert not copies
    with pytest.raises(AttributeError):
        V2Config.read_network().remote_access.vibe_cloud.enabled = False
    detached = V2Config.load()
    detached.remote_access.vibe_cloud.enabled = False
    assert V2Config.read_network().remote_access.vibe_cloud.enabled
    config.remote_access.vibe_cloud.public_url = "https://other.example.com"
    config.save()
    response = client.get(url, base_url=REMOTE_ORIGIN)
    assert response.status_code == 503 and response.get_json()["error"] == "remote_access_host_mismatch"


def test_bootstrap_reuses_only_unchanged_agent_repair(monkeypatch, tmp_path):
    calls = []
    original = VibeAgentStore.ensure_builtin_default_agents

    def record(self, backends):
        calls.append(self.db_path)
        return original(self, backends)

    monkeypatch.setattr(VibeAgentStore, "ensure_builtin_default_agents", record)
    client = ui_server.app.test_client()

    def bootstrap():
        response = client.get(f"/api/sessions/{session}/bootstrap", base_url="http://localhost")
        assert response.status_code == 200
        payload = response.get_json()
        assert payload["agents"] and payload["config"]
        return {row["name"]: row for row in payload["agents"]}

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config, ids = _setup_state(tmp_path)
    session = ids["session_a"]
    bootstrap()  # initial writes must not certify an unverified generation
    bootstrap()
    queries = []
    engine = get_cached_sqlite_engine()

    def collect(_conn, _cursor, statement, *_):
        queries.append(statement)

    event.listen(engine, "before_cursor_execute", collect)
    try:
        calls.clear()
        bootstrap()
        warm = len(queries)
        assert not calls
        config.agents.codex.enabled = not config.agents.codex.enabled
        config.save()
        queries.clear()
        assert bootstrap()["codex"]["enabled"] is config.agents.codex.enabled
        assert len(queries) > warm and calls == [paths.get_sqlite_state_path()]
    finally:
        event.remove(engine, "before_cursor_execute", collect)

    bootstrap()
    calls.clear()
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as other, other:
        assert other.execute("DELETE FROM agents WHERE name = 'vibey'").rowcount == 1
    assert "vibey" in bootstrap() and calls == [paths.get_sqlite_state_path()]
    bootstrap()
    calls.clear()
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agents SET enabled = 0 WHERE name = 'main'")
    bootstrap()
    assert calls == [paths.get_sqlite_state_path()]
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT enabled FROM agents WHERE name = 'main'").scalar_one() == 1

    second = tmp_path / "another"
    monkeypatch.setenv("AVIBE_HOME", str(second))
    _, ids = _setup_state(second)
    session = ids["session_a"]
    assert "vibey" in bootstrap() and calls[-1] == paths.get_sqlite_state_path()


@pytest.mark.asyncio
@pytest.mark.parametrize("route, code", [("quota", "quota_auto_continue_disabled"), ("queue", "not_found")])
async def test_session_denial_allows_loop_tick_during_sqlite_read(monkeypatch, route, code):
    loop = asyncio.get_running_loop()
    tick = threading.Event()
    observed = []

    def blocked(*_):
        loop.call_soon_threadsafe(tick.set)
        observed.append(tick.wait(timeout=2))
        return route == "queue"

    monkeypatch.setattr(state_switches, "quota_auto_continue_enabled", blocked)
    monkeypatch.setattr(agent_session_rows, "is_bot_session", blocked)
    monkeypatch.setattr(internal_client, "send_now", AsyncMock())
    monkeypatch.setattr(internal_client, "cancel_quota_continuation", AsyncMock())
    with ui_server.app.test_request_context("/api/sessions/example", method="POST"):
        ui_server.g.authorization_context = SimpleNamespace(is_instance_owner=False)
        handler = ui_server.sessions_cancel_quota_continuation if route == "quota" else ui_server.sessions_queue_send_now
        response, status = await handler("ses_main", "missing")
    assert observed == [True]
    assert status == 404 and response.body == ui_server.jsonify({"ok": False, "code": code}).body
    internal_client.send_now.assert_not_awaited()
    internal_client.cancel_quota_continuation.assert_not_awaited()
