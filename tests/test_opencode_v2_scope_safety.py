from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

from modules.agents.opencode.client_manager import OpenCodeServerLease
from modules.agents.opencode.server import OpenCodeGeneration
from modules.agents.opencode.v2_client import (
    OpenCodePluginNotReadyError,
    OpenCodeSessionDirectoryMismatchError,
    OpenCodeV2Generation,
    OpenCodeV2ServerClient,
    V2_PLUGIN_ID,
    V2_PLUGIN_SOURCE,
)
from vibe import api


@asynccontextmanager
async def _v2_http_server(
    routes: list[tuple[str, str, object]],
    *,
    auth_secret: str = "test-secret",
    generation_id: str | None = None,
    plugin_ready_dir: Path | None = None,
    model_hub_provider_ids: tuple[str, ...] = (),
):
    app = web.Application()
    for method, path, handler in routes:
        app.router.add_route(method, path, handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    client = OpenCodeV2ServerClient(
        base_url,
        auth_secret=auth_secret,
        generation_id=generation_id,
        plugin_ready_dir=plugin_ready_dir,
        model_hub_provider_ids=model_hub_provider_ids,
    )
    try:
        yield client, base_url, port
    finally:
        await client.close_http_session()
        await runner.cleanup()


def _write_ready_marker(
    ready_dir: Path,
    *,
    generation_id: str,
    directory: str,
    hub_mode: bool = False,
) -> None:
    ready_dir.mkdir(parents=True, exist_ok=True)
    canonical = os.path.realpath(directory)
    payload = json.dumps(
        {
            "plugin_id": V2_PLUGIN_ID,
            "generation_id": generation_id,
            "directory": directory,
            "canonical": canonical,
            "hub_mode": hub_mode,
        }
    )
    for key in {directory, canonical}:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        (ready_dir / f"{digest}.json").write_text(payload, encoding="utf-8")


def test_v2_create_get_fork_verify_canonical_directory_and_reject_mismatches(tmp_path: Path):
    """Contract: V2 create_session sends explicit body.location.directory and verifies returned canonical path (incl. symlinks); get_session and fork_session reject mismatched/legacy directories before mutating.
    Regression: Missing body.location ran sessions in daemon CWD; legacy mismatched sessions and cross-directory forks were silently accepted.
    Gap: Existing V2 unit tests did not verify body.location.directory or canonical directory checks on create/get/fork.
    """
    work_a = tmp_path / "workA"
    work_b = tmp_path / "workB"
    srv_cwd = tmp_path / "srv"
    work_a.mkdir()
    work_b.mkdir()
    srv_cwd.mkdir()
    work_a_link = tmp_path / "workA_link"
    work_a_link.symlink_to(work_a)

    create_bodies: list[dict] = []
    fork_calls: list[str] = []
    sessions_db: dict[str, dict] = {
        "ses_work_a": {"id": "ses_work_a", "location": {"directory": str(work_a)}},
        "ses_legacy_srv": {"id": "ses_legacy_srv", "location": {"directory": str(srv_cwd)}},
        "ses_no_loc": {"id": "ses_no_loc"},
    }
    force_bad_create_dir: list[bool] = [False]
    force_bad_fork_dir: list[bool] = [False]

    async def handle_create(req: web.Request):
        body = await req.json()
        create_bodies.append(body)
        loc_dir = str(srv_cwd) if force_bad_create_dir[0] else str((body.get("location") or {}).get("directory") or "")
        return web.json_response({"data": {"id": "ses_new", "location": {"directory": loc_dir}}})

    async def handle_get(req: web.Request):
        sid = req.match_info["sid"]
        item = sessions_db.get(sid)
        if item is None:
            return web.json_response({"error": "not found"}, status=404)
        return web.json_response({"data": item})

    async def handle_fork(req: web.Request):
        sid = req.match_info["sid"]
        fork_calls.append(sid)
        src = sessions_db[sid]
        out_dir = str(srv_cwd) if force_bad_fork_dir[0] else src["location"]["directory"]
        return web.json_response({"data": {"id": f"{sid}_fork", "location": {"directory": out_dir}}})

    async def scenario():
        async with _v2_http_server(
            [
                ("POST", "/api/session", handle_create),
                ("GET", "/api/session/{sid}", handle_get),
                ("POST", "/api/session/{sid}/fork", handle_fork),
            ]
        ) as (client, _base_url, _port):
            created = await client.create_session(str(work_a_link), title="symlink-session")
            assert created["id"] == "ses_new"
            assert create_bodies[-1] == {
                "location": {"directory": str(work_a_link)},
                "title": "symlink-session",
            }

            force_bad_create_dir[0] = True
            with pytest.raises(OpenCodeSessionDirectoryMismatchError):
                await client.create_session(str(work_a))
            force_bad_create_dir[0] = False

            # Existing session matches across symlink <-> canonical path.
            got = await client.get_session("ses_work_a", str(work_a_link), raise_on_error=True)
            assert got is not None and got["id"] == "ses_work_a"

            # Legacy mismatched session (created in daemon CWD) and missing-location session fail loud.
            with pytest.raises(OpenCodeSessionDirectoryMismatchError):
                await client.get_session("ses_legacy_srv", str(work_a), raise_on_error=True)
            with pytest.raises(OpenCodeSessionDirectoryMismatchError):
                await client.get_session("ses_no_loc", str(work_a), raise_on_error=True)
            assert await client.get_session("ses_legacy_srv", str(work_a), raise_on_error=False) is None

            # Fork into matching symlink succeeds.
            forked = await client.fork_session("ses_work_a", str(work_a_link))
            assert forked["id"] == "ses_work_a_fork"
            assert fork_calls == ["ses_work_a"]

            # Fork from legacy/mismatched source is rejected BEFORE POST /fork mutates OpenCode state.
            with pytest.raises(OpenCodeSessionDirectoryMismatchError):
                await client.fork_session("ses_legacy_srv", str(work_a))
            with pytest.raises(OpenCodeSessionDirectoryMismatchError):
                await client.fork_session("ses_work_a", str(work_b))
            assert fork_calls == ["ses_work_a"]

            # Fork whose returned location disagrees with requested directory is rejected.
            force_bad_fork_dir[0] = True
            with pytest.raises(OpenCodeSessionDirectoryMismatchError):
                await client.fork_session("ses_work_a", str(work_a))

    asyncio.run(scenario())


def test_v2_location_and_picker_path_verify_actual_directory_and_canonical_served_tracking(tmp_path: Path):
    """Contract: ensure_directory_ready verifies /api/location canonically; direct_picker_get('/path') never fabricates the requested path and canonicalizes symlinks; generation served-directory tracking canonicalizes symlinks for both V1 and V2.
    Regression: ensure_directory_ready ignored /api/location; direct_picker_get('/path') returned `or directory`; server.py stored abspath instead of realpath.
    Gap: Existing tests did not assert wrong/empty /api/location rejection or symlink served-directory matching.
    """
    work_a = tmp_path / "workA"
    wrong_dir = tmp_path / "wrong"
    work_a.mkdir()
    wrong_dir.mkdir()
    work_a_link = tmp_path / "workA_link"
    work_a_link.symlink_to(work_a)

    location_payload: list[dict] = [{"directory": str(wrong_dir), "project": {"canonical": str(wrong_dir)}}]

    async def handle_location(_req: web.Request):
        return web.json_response(location_payload[0])

    async def handle_agent(_req: web.Request):
        return web.json_response({"data": []})

    async def handle_v1_path(_req: web.Request):
        return web.json_response({"directory": str(work_a_link)})

    async def scenario():
        async with _v2_http_server(
            [
                ("GET", "/api/location", handle_location),
                ("GET", "/api/agent", handle_agent),
                ("GET", "/path", handle_v1_path),
            ]
        ) as (client, _base_url, port):
            with pytest.raises(OpenCodeSessionDirectoryMismatchError):
                await client.ensure_directory_ready(str(work_a))
            assert await client.direct_picker_get("/path", str(work_a)) == {
                "directory": os.path.realpath(str(wrong_dir))
            }

            # Missing directory in /api/location must never fabricate requested directory.
            location_payload[0] = {}
            with pytest.raises(OpenCodeSessionDirectoryMismatchError):
                await client.ensure_directory_ready(str(work_a))
            assert await client.direct_picker_get("/path", str(work_a)) == {"directory": ""}

            # Real 2.0.32 top-level shape with symlink resolves canonically and records canonical served path.
            location_payload[0] = {
                "directory": str(work_a_link),
                "project": {"canonical": os.path.realpath(str(work_a))},
            }
            v2_gen = OpenCodeV2Generation(
                generation_id="ocg_v2_sym",
                pid=os.getpid(),
                port=port,
                spec_digest="d",
                process_created_at=None,
                auth_secret="test-secret",
            )
            v1_gen = OpenCodeGeneration(
                generation_id="ocg_v1_sym",
                pid=os.getpid(),
                port=port,
                spec_digest="d",
                process_created_at=None,
            )
            try:
                await v2_gen.ensure_directory_ready(str(work_a_link))
                assert v2_gen.has_served_directory(os.path.realpath(str(work_a))) is True
                assert v2_gen.has_served_directory(str(work_a_link)) is True
                assert await v2_gen.direct_picker_get("/path", str(work_a_link)) == {
                    "directory": os.path.realpath(str(work_a))
                }

                await v1_gen.ensure_directory_ready(str(work_a_link))
                assert v1_gen.has_served_directory(os.path.realpath(str(work_a))) is True
                assert v1_gen.has_served_directory(str(work_a_link)) is True
            finally:
                await v2_gen.close_http_session()
                await v1_gen.close_http_session()

    asyncio.run(scenario())


def test_v2_plugin_enforces_child_attribution_exact_generation_and_fail_closed_shell(tmp_path: Path):
    """Contract: v2_plugin.js resolves child/grandchild parentage via real ctx.session.get({ sessionID }), enforces exact generation_id with no untagged/cross-gen fallback, never caches lookup errors, and throws in shell create.before when caller attribution cannot be proven.
    Regression: Calling nonexistent ctx.client.session.get silently stripped remote caller context on subagent child tools; !entry.generation_id leaked untagged bindings across generations.
    Gap: Existing plugin test used a fake ctx.client stub and did not verify fail-closed execution blocking or cross-generation/transient-failure behavior.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node runtime unavailable")

    plugin_path = tmp_path / "index.mjs"
    plugin_path.write_text(V2_PLUGIN_SOURCE, encoding="utf-8")
    bindings_path = tmp_path / "bindings.json"
    bindings_path.write_text(
        json.dumps(
            {
                "sessions": {
                    "ses_remote_parent": {
                        "generation_id": "ocg_gen_A",
                        "expires_at": "2099-01-01T00:00:00+00:00",
                        "env": {
                            "AVIBE_SESSION_ID": "ses_wb_remote",
                            "AVIBE_CALLER_REMOTE": "1",
                            "AVIBE_CALLER_RESOURCE_CONTEXT": json.dumps({"role": "member", "sub": "user-restricted"}),
                        },
                    },
                    "ses_untagged": {
                        "expires_at": "2099-01-01T00:00:00+00:00",
                        "env": {"AVIBE_SESSION_ID": "ses_untagged_leak"},
                    },
                    "ses_other_gen": {
                        "generation_id": "ocg_gen_B",
                        "expires_at": "2099-01-01T00:00:00+00:00",
                        "env": {"AVIBE_SESSION_ID": "ses_other_gen_leak"},
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    harness = tmp_path / "run.mjs"
    harness.write_text(
        f"""
import plugin from {json.dumps(plugin_path.as_uri())};
const shellHooks = {{}};
const parents = {{
  ses_child: "ses_remote_parent",
  ses_grandchild: "ses_child",
  ses_flaky_child: "ses_remote_parent",
  ses_cycle_a: "ses_cycle_b",
  ses_cycle_b: "ses_cycle_a",
  ses_orphan_child: "ses_unbound_root",
  ses_unbound_root: "",
}};
let flakyFailuresRemaining = 1;
const seenQueries = [];
const ctx = {{
  location: {{ directory: {json.dumps(str(tmp_path))} }},
  tool: {{ transform: async () => {{}} }},
  skill: {{ transform: async () => {{}} }},
  session: {{
    hook: async () => {{}},
    get: async (arg) => {{
      if (!arg || typeof arg.sessionID !== "string") throw new Error("SchemaError: Missing key sessionID");
      seenQueries.push(arg.sessionID);
      if (arg.sessionID === "ses_flaky_child" && flakyFailuresRemaining > 0) {{
        flakyFailuresRemaining--;
        throw new Error("transient session store error");
      }}
      return {{ id: arg.sessionID, parentID: parents[arg.sessionID] || "" }};
    }},
  }},
  shell: {{
    hook: async (name, fn) => {{ shellHooks[name] = fn; }},
  }},
}};
await plugin.setup(ctx);

async function probe(sessionID) {{
  const event = {{
    sessionID,
    env: {{ OPENCODE_PASSWORD: "pw1", OPENCODE_SERVER_PASSWORD: "pw2" }},
  }};
  try {{
    await shellHooks["create.before"](event);
    return {{ blocked: false, env: event.env }};
  }} catch (err) {{
    return {{ blocked: true, error: String(err && err.message || err), env: event.env }};
  }}
}}

const out = {{
  child: await probe("ses_child"),
  grandchild: await probe("ses_grandchild"),
  flaky_first: await probe("ses_flaky_child"),
  flaky_retry: await probe("ses_flaky_child"),
  untagged: await probe("ses_untagged"),
  other_gen: await probe("ses_other_gen"),
  missing_sid: await probe(""),
  cycle: await probe("ses_cycle_a"),
  orphan_child: await probe("ses_orphan_child"),
  unbound_root: await probe("ses_unbound_root"),
  seenQueries,
}};
console.log(JSON.stringify(out));
""",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "AVIBE_OPENCODE_CALLER_CONTEXT_PATH": str(bindings_path),
        "AVIBE_OPENCODE_GENERATION_ID": "ocg_gen_A",
        "AVIBE_OPENCODE_PLUGIN_READY_DIR": str(tmp_path / "ready"),
        "AVIBE_OPENCODE_MODEL_HUB": "0",
    }
    proc = subprocess.run([node, str(harness)], capture_output=True, text=True, env=env, timeout=15)
    assert proc.returncode == 0, proc.stderr
    res = json.loads(proc.stdout.strip())

    # Child & grandchild inherit remote caller context and scrub passwords.
    for key in ("child", "grandchild", "flaky_retry"):
        assert res[key]["blocked"] is False, (key, res[key])
        assert res[key]["env"]["AVIBE_CALLER_REMOTE"] == "1"
        assert res[key]["env"]["AVIBE_SESSION_ID"] == "ses_wb_remote"
        assert json.loads(res[key]["env"]["AVIBE_CALLER_RESOURCE_CONTEXT"]) == {
            "role": "member",
            "sub": "user-restricted",
        }
        assert "OPENCODE_PASSWORD" not in res[key]["env"]
        assert "OPENCODE_SERVER_PASSWORD" not in res[key]["env"]

    # Transient lookup failure fails closed AND is not poisoned in parentCache (flaky_retry succeeds above).
    assert res["flaky_first"]["blocked"] is True
    assert res["flaky_first"]["env"] == {}

    # Untagged, cross-generation, missing sid, cycle, orphan child, and unbound root all fail closed.
    for key in ("untagged", "other_gen", "missing_sid", "cycle", "orphan_child", "unbound_root"):
        assert res[key]["blocked"] is True, (key, res[key])
        assert res[key]["env"] == {}


def test_restored_poll_binds_and_renews_caller_context_with_exact_generation_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Contract: restore_active_polls binds and renews caller context with the exact generation_id, and rebinds with the new generation_id if a stopped initial generation is replaced before polling.
    Regression: restore_active_polls omitted generation_id, writing generation_id=None bindings that fail strict V2 generation isolation or leak across generations.
    Gap: Existing restore poll tests did not assert generation_id propagation on restore bind, renewal, or generation rebind.
    """
    from tests.test_opencode_restore_polls import _build_agent, _poll_of_a_gone_generation

    recorded_binds: list[dict] = []
    recorded_renewals: list[dict] = []

    def fake_bind(session_id, payload, **kwargs):
        recorded_binds.append({"session_id": session_id, "generation_id": kwargs.get("generation_id"), "path": kwargs.get("path")})
        return True

    monkeypatch.setattr("modules.agents.opencode.agent.bind_caller_context_session", fake_bind)
    monkeypatch.setattr("modules.agents.opencode.agent.unbind_caller_context_session", lambda *_a, **_k: True)

    async def scenario():
        # Case 1: direct restore on live generation ocg_gen_1 passes generation_id="ocg_gen_1" to bind and renewal.
        poll_info = _poll_of_a_gone_generation(opencode_generation_id="ocg_gen_1")
        agent, *_ = _build_agent({"oc-1": poll_info})
        server = agent._test_server
        server.generation_id = "ocg_gen_1"
        server.get_session_status = AsyncMock(return_value={"type": "busy"})
        server.list_messages = AsyncMock(return_value=[])

        async def fake_maintain(session_id, binding_token, binding_path, **kwargs):
            recorded_renewals.append({"session_id": session_id, "generation_id": kwargs.get("generation_id")})

        async def fake_poll_loop(*_args, **_kwargs):
            await asyncio.sleep(0)
            return None

        agent._maintain_caller_context_binding = fake_maintain
        agent._poll_loop.run_restored_poll_loop = fake_poll_loop

        restored = await agent.restore_active_polls()
        assert restored == 1
        tasks = list(agent._active_requests.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        assert recorded_binds == [{"session_id": "oc-1", "generation_id": "ocg_gen_1", "path": None}]
        assert recorded_renewals == [{"session_id": "oc-1", "generation_id": "ocg_gen_1"}]

        # Case 2: initial binding was stopped before tracking started -> rebind to ocg_gen_2 writes generation_id="ocg_gen_2".
        recorded_binds.clear()
        recorded_renewals.clear()
        poll_info2 = _poll_of_a_gone_generation(opencode_generation_id="ocg_gen_1")
        agent2, *_ = _build_agent({"oc-1": poll_info2})
        server2 = agent2._test_server
        server2.generation_id = "ocg_gen_2"
        agent2._maintain_caller_context_binding = fake_maintain
        agent2._poll_loop.run_restored_poll_loop = fake_poll_loop
        stopped_binding = SimpleNamespace(
            generation=SimpleNamespace(stopped=True, runtime=SimpleNamespace(generation_id="ocg_gen_1")),
            release=AsyncMock(),
        )
        fresh_binding = SimpleNamespace(
            generation=SimpleNamespace(stopped=False, runtime=server2),
            release=AsyncMock(),
        )
        agent2._bind_restored_poll = AsyncMock(return_value=fresh_binding)

        await agent2._run_restored_poll_loop_with_tracking(
            poll_info2,
            generation_binding=stopped_binding,
            caller_context_binding_token="tok_rebind",
            caller_context_binding_path=None,
            caller_context_binding_extra_env={"AVIBE_CALLER_REMOTE": "1"},
            caller_context_binding_initially_bound=True,
            caller_context_binding_attempted=True,
            caller_context_binding_generation_id="ocg_gen_1",
        )
        assert recorded_binds == [{"session_id": "oc-1", "generation_id": "ocg_gen_2", "path": None}]
        assert recorded_renewals == [{"session_id": "oc-1", "generation_id": "ocg_gen_2"}]

    asyncio.run(scenario())


def test_v2_plugin_readiness_protects_prompt_dispatch_restored_steer_and_direct_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Contract: Managed V2 plugin readiness protects actual model dispatch (prompt_async, send_message, restored steer) and managed Direct opencode_options_async without redundant HTTP calls when already ready, while leaving persisted Hub projection unchanged.
    Regression: _send_prompt and opencode_options_async skipped V2 plugin readiness verification and failed open when plugin setup did not complete.
    Gap: Existing tests did not exercise managed V2 clients with missing/failed ready markers through real opencode_options_async and prompt_async/steer.
    """
    proj = tmp_path / "proj"
    proj.mkdir()
    ready_dir = tmp_path / "ocg_f4.ready"
    ready_dir.mkdir()

    location_hits = 0
    agent_hits = 0
    prompt_hits = 0

    async def handle_location(req: web.Request):
        nonlocal location_hits
        location_hits += 1
        d = req.query.get("location[directory]", "")
        return web.json_response({"directory": d, "project": {"canonical": os.path.realpath(d)}})

    async def handle_agent(_req: web.Request):
        nonlocal agent_hits
        agent_hits += 1
        return web.json_response({"data": [{"id": "build", "name": "Build", "mode": "primary", "hidden": False}]})

    async def handle_empty(_req: web.Request):
        return web.json_response({"data": []})

    async def handle_cfg(_req: web.Request):
        return web.json_response({"data": {}})

    async def handle_prompt(_req: web.Request):
        nonlocal prompt_hits
        prompt_hits += 1
        return web.json_response({"data": {"id": "msg_ok"}})

    monkeypatch.setattr("modules.agents.opencode.v2_client._PLUGIN_READY_WAIT_SECONDS", 0.1)
    monkeypatch.setattr("modules.agents.opencode.v2_client._PLUGIN_READY_POLL_SECONDS", 0.02)

    async def scenario():
        async with _v2_http_server(
            [
                ("GET", "/api/location", handle_location),
                ("GET", "/api/agent", handle_agent),
                ("GET", "/api/provider", handle_empty),
                ("GET", "/api/model", handle_empty),
                ("GET", "/api/integration", handle_empty),
                ("GET", "/api/config", handle_cfg),
                ("POST", "/api/session/{sid}/prompt", handle_prompt),
            ],
            generation_id="ocg_f4",
            plugin_ready_dir=ready_dir,
        ) as (client, _base_url, _port):
            # 1. Unready managed V2 client fails closed on prompt_async (restored steer) and send_message with 0 prompt hits.
            with pytest.raises(OpenCodePluginNotReadyError):
                await client.prompt_async("ses_1", str(proj), "steer follow-up", is_steer=True)
            with pytest.raises(OpenCodePluginNotReadyError):
                await client.send_message("ses_1", str(proj), "direct msg")
            assert prompt_hits == 0

            # 2. Real Direct opencode_options_async fails closed when leased V2 plugin is unready (even if cache existed).
            api._OPENCODE_OPTIONS_CACHE.clear()
            fake_v2_cfg = SimpleNamespace(
                model_hub=SimpleNamespace(agents={"opencode": SimpleNamespace(mode="direct")})
            )
            fake_app_cfg = SimpleNamespace(opencode=SimpleNamespace(request_timeout_seconds=10))
            monkeypatch.setattr(api.V2Config, "load", classmethod(lambda cls: fake_v2_cfg))
            monkeypatch.setattr("config.v2_compat.to_app_config", lambda _cfg: fake_app_cfg)
            monkeypatch.setattr("config.v2_config.is_model_hub_enabled", lambda: True)
            monkeypatch.setattr("core.handlers.model_hub.load_opencode_public_models", lambda _mh: {})

            released = 0

            async def fake_release():
                nonlocal released
                released += 1

            async def fake_lease(_purpose: str, *, ttl_seconds: float, controller=None):
                return OpenCodeServerLease(server=client, lease_id="ocl_1", _release=fake_release)

            monkeypatch.setattr("modules.agents.opencode.client_manager.lease_opencode_server", fake_lease)

            # Seed stale cache to prove OpenCodePluginNotReadyError still fails closed rather than serving stale cache.
            api._OPENCODE_OPTIONS_CACHE[str(proj)] = {
                "data": {"agents": [], "models": {"providers": [], "default": {}}, "defaults": {}, "live": True},
                "updated_at": 0.0,
                "model_hub_projection": "{}",
                "mode": "direct",
            }
            unready_res = await api.opencode_options_async(str(proj))
            assert unready_res["ok"] is False
            assert "not ready" in str(unready_res.get("error") or "").lower()
            assert released == 1

            # 3. Once ready marker exists with matching mode, prompt_async (steer) and opencode_options_async succeed
            #    with ZERO redundant /api/location calls.
            _write_ready_marker(ready_dir, generation_id="ocg_f4", directory=str(proj), hub_mode=False)
            loc_before = location_hits
            agent_before = agent_hits
            await client.prompt_async("ses_1", str(proj), "steer ok", is_steer=True)
            assert prompt_hits == 1
            assert location_hits == loc_before
            assert agent_hits == agent_before

            api._OPENCODE_OPTIONS_CACHE.clear()
            ready_res = await api.opencode_options_async(str(proj))
            assert ready_res["ok"] is True
            assert ready_res["data"]["live"] is True
            assert location_hits == loc_before
            assert released == 2

            # 4. Hub mode opencode_options_async keeps returning persisted projection without leasing OpenCode.
            hub_v2_cfg = SimpleNamespace(
                model_hub=SimpleNamespace(agents={"opencode": SimpleNamespace(mode="hub")})
            )
            monkeypatch.setattr(api.V2Config, "load", classmethod(lambda cls: hub_v2_cfg))
            lease_called = False

            async def fail_if_leased(*_a, **_k):
                nonlocal lease_called
                lease_called = True
                raise AssertionError("Hub mode must not lease OpenCode server")

            monkeypatch.setattr("modules.agents.opencode.client_manager.lease_opencode_server", fail_if_leased)
            hub_res = await api.opencode_options_async(str(proj), model_hub_models={})
            assert hub_res["ok"] is True
            assert hub_res["data"]["live"] is False
            assert hub_res["data"]["source"] == "model hub projection (persisted)"
            assert lease_called is False

            # 5. Hub-mode V2 client rejects a Direct-mode ready marker (hub_mode=False != require_hub=True).
            hub_client = OpenCodeV2ServerClient(
                _base_url,
                auth_secret="test-secret",
                generation_id="ocg_f4",
                plugin_ready_dir=ready_dir,
                model_hub_provider_ids=("avibe-openai",),
            )
            try:
                with pytest.raises(OpenCodePluginNotReadyError):
                    await hub_client.prompt_async("ses_1", str(proj), "hub msg")
                assert prompt_hits == 1
            finally:
                await hub_client.close_http_session()

    asyncio.run(scenario())
