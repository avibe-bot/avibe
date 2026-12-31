"""Hermetic tests for AntigravityAgent, rules/hooks, model+effort selection, lifecycle, and host hooks."""

from __future__ import annotations

from tests.helpers.antigravity_harness import make_native_provider

import asyncio
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from config.v2_sessions import SessionsStore
from core.agent_tool_policy import ALWAYS_SESSION_ONLY_TOOL_NAMES, check_tool_call
from core.caller_context import AVIBE_CALLER_RESOURCE_CONTEXT_ENV, AVIBE_CALLER_SOURCE_ENV, AVIBE_RUN_ID_ENV, AVIBE_SESSION_ID_ENV
from core.native_dispatch_phase import DISPATCH_PHASE_PREWRITE, prewrite_failure_evidence, set_dispatch_phase
from core.run_settlement import SETTLED_BY_STOPPED
from core.services.agent_steering import ActiveSteerTarget, SteerOutcome, SteerReconcileRequest, SteerRequest
from core.services.running_agents import _resolve_live_state, end_running_agent, snapshot_running_agents
from modules.agents.acp import runtime_base as acp_runtime_module
from modules.agents.acp.client import AcpRpcError
from modules.agents.antigravity.agent import AntigravityAgent, build_antigravity_env
from modules.agents.antigravity.rules import MAX_RULE_FILE_BYTES, MAX_RULE_TOTAL_BYTES, render_session_rules
from modules.agents.antigravity.models import AntigravityModelSelectionError, apply_model_and_effort
from modules.agents.antigravity.auth import AGY_CLI_DISABLE_AUTO_UPDATE_ENV
from modules.agents.antigravity import agent as agy_agent_module
from modules.agents.antigravity.agent import resolve_antigravity_cli_path
from modules.sessions_facade import SessionsFacade
from storage import agent_session_rows
from storage.importer import ensure_sqlite_state
from vibe.i18n import t as i18n_t
from tests.helpers.antigravity_harness import FakeController, FakeOwnershipProvider, FakeSessions, antigravity_config, app_config, create_fake_agy_shim, make_agent_harness, make_request, read_jsonl, read_session_row
from tests.helpers.fake_acp_server import make_acp_capabilities, make_model_config_options


def _peer_opt(state_file: Path, session_id: str, option_id: str) -> str | None:
    opts = json.loads(state_file.read_text(encoding="utf-8"))["sessions"][session_id]["configOptions"]
    return next((o.get("currentValue") for o in opts if o.get("id") == option_id), None)


@pytest.mark.asyncio
async def test_launch_argv_and_env_contract_for_execution_and_passive_list(tmp_path: Path) -> None:
    async with make_agent_harness(tmp_path, auth_mode="gemini-api-key", api_key="test-gemini-key", base_url="https://gemini.example.test/v1") as h:
        await h.agent.handle_message(make_request(message="stream_all", workdir=h.workdir, model="model-alpha", subagent_name="reviewer"))
        launches = h.launches()
        assert len(launches) == 1 and launches[0]["argv"] == ["acp", "--disable-telemetry", "--dangerously-skip-permissions", "--agent", "reviewer"]
        assert Path(launches[0]["env"]["AVIBE_BUILTIN_SKILLS_ROOT"]) == Path(os.environ["AVIBE_HOME"]).resolve() / "builtin-skills"
        assert (launches[0]["env"][AGY_CLI_DISABLE_AUTO_UPDATE_ENV], launches[0]["env"]["GEMINI_API_KEY"], launches[0]["env"]["GOOGLE_GEMINI_BASE_URL"], launches[0]["env"][AVIBE_SESSION_ID_ENV]) == (
            "true", "test-gemini-key", "https://gemini.example.test/v1", "ses_1"
        )

        adc_env = build_antigravity_env(antigravity_config(h.shim, auth_mode="agent-platform", gcp_project="proj-123", gcp_location="us-central1"), base_env={"PATH": os.environ.get("PATH", "")})
        assert (adc_env[AGY_CLI_DISABLE_AUTO_UPDATE_ENV], adc_env["GOOGLE_CLOUD_PROJECT"], adc_env["GOOGLE_CLOUD_LOCATION"]) == ("true", "proj-123", "us-central1")

        provider = make_native_provider(cli_path=str(h.shim), config=h.agy_cfg)
        items = await asyncio.to_thread(provider.list_metadata, str(h.workdir))
        assert len(items) == 1 and (items[0].agent, items[0].agent_prefix, items[0].native_session_id) == ("antigravity", "ag", "sess-1")
        assert provider.hydrate_preview(items[0]).last_agent_message == "Update greeting"
        title = await asyncio.to_thread(provider.get_title, native_session_id="sess-1", working_path=str(h.workdir))
        assert title is not None and (title.title, title.source) == ("Update greeting", "backend")
        assert len(h.launches()) >= 2 and all("--dangerously-skip-permissions" not in p["argv"] and "--disable-telemetry" in p["argv"] and p["env"][AGY_CLI_DISABLE_AUTO_UPDATE_ENV] == "true" for p in h.launches()[1:])


@pytest.mark.asyncio
async def test_live_env_never_inherits_gemini_api_key_and_missing_key_fails_without_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inherited = {
        "PATH": os.environ.get("PATH", ""),
        "GEMINI_API_KEY": "controller-secret-key",
        "GOOGLE_GEMINI_BASE_URL": "https://inherited.example.test/v1",
    }

    for mode, api_key in (("gemini-api-key", ""), ("gemini-api-key", "   "), ("agent-platform", "ignored"), ("oauth-personal", "ignored")):
        env = build_antigravity_env(
            antigravity_config("agy", auth_mode=mode, api_key=api_key),
            base_env=inherited,
            caller_env={"GEMINI_API_KEY": "caller-secret", "GOOGLE_GEMINI_BASE_URL": "https://caller.example.test/v1"},
        )
        assert env[AGY_CLI_DISABLE_AUTO_UPDATE_ENV] == "true"
        assert "GEMINI_API_KEY" not in env and "GOOGLE_GEMINI_BASE_URL" not in env

    configured = build_antigravity_env(
        antigravity_config("agy", auth_mode="gemini-api-key", api_key="cfg-key", base_url=""),
        base_env=inherited,
    )
    assert configured["GEMINI_API_KEY"] == "cfg-key"
    assert "GOOGLE_GEMINI_BASE_URL" not in configured

    monkeypatch.setenv("GEMINI_API_KEY", "controller-secret-key")
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", "https://inherited.example.test/v1")
    async with make_agent_harness(tmp_path, auth_mode="gemini-api-key", api_key="", name="empty-key") as h:
        req = make_request(message="hello", workdir=h.workdir, model="model-alpha")
        set_dispatch_phase(req.context, DISPATCH_PHASE_PREWRITE)
        await h.agent.handle_message(req)
        assert h.launches() == []
        assert prewrite_failure_evidence(req.context).get("reason") == "auth_required"
        assert h.controller.events("result")[0][2].get("is_error") is True
        note = h.controller.events("notify")[0][1]
        assert "needs you to sign in" in note and "Gemini API key is not configured." in note

        provider = make_native_provider(cli_path=str(h.shim), config=h.agy_cfg)
        assert await asyncio.to_thread(provider.list_metadata, str(h.workdir)) == []
        assert h.launches() == []


@pytest.mark.asyncio
async def test_build_launch_runs_env_and_rules_prep_off_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with make_agent_harness(tmp_path, cli_path="agy") as h:
        loop_tid, observed = threading.get_ident(), {}
        for attr in ("build_antigravity_env", "managed_skill_environment", "render_session_rules"):
            orig = getattr(agy_agent_module, attr)
            monkeypatch.setattr(agy_agent_module, attr, lambda *a, _a=attr, _o=orig, **kw: (observed.__setitem__(_a, threading.get_ident()), _o(*a, **kw))[1])
        req = make_request(message="hello", workdir=h.workdir)
        h.agent.ensure_agent_session_id(req)
        await h.agent._build_launch(req, runtime_key=req.composite_session_id, resolved_model="model-alpha")
        assert len(observed) == 3 and all(tid != loop_tid for tid in observed.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("desktop_runtime", [False, True])
async def test_resolve_antigravity_cli_path_normalizes_explicit_paths_and_launches_from_other_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, desktop_runtime: bool
) -> None:
    service_dir, workspace_dir, empty_path = tmp_path / "service-cwd", tmp_path / "other-workspace", tmp_path / "empty-path"
    for d in (service_dir, workspace_dir, empty_path):
        d.mkdir()
    monkeypatch.chdir(service_dir)
    monkeypatch.setenv("PATH", str(empty_path))
    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1") if desktop_runtime else monkeypatch.delenv("AVIBE_DESKTOP_MANAGED_RUNTIME", raising=False)

    tilde_shim = create_fake_agy_shim(Path.home() / ".local" / "bin", state_file=tmp_path / f"t-{desktop_runtime}.json", launch_log=tmp_path / f"tl-{desktop_runtime}.jsonl", name="agy")
    rel_shim = create_fake_agy_shim(service_dir / "bin", state_file=tmp_path / f"r-{desktop_runtime}.json", launch_log=tmp_path / f"rl-{desktop_runtime}.jsonl", name="agy")

    assert resolve_antigravity_cli_path("~/.local/bin/agy") == str(tilde_shim.absolute())
    assert resolve_antigravity_cli_path("./bin/agy") == str(rel_shim.absolute())
    assert resolve_antigravity_cli_path("~/.local/bin/missing-agy") == str((Path.home() / ".local" / "bin" / "missing-agy").absolute())
    assert resolve_antigravity_cli_path("./bin/missing-agy") == str((service_dir / "bin" / "missing-agy").absolute())
    assert resolve_antigravity_cli_path("missing-bare-agy") == "missing-bare-agy"

    for selector, tag in (("~/.local/bin/agy", "tilde"), ("./bin/agy", "rel")):
        async with make_agent_harness(tmp_path, workdir=workspace_dir, cli_path=selector, name=f"exp-{tag}-{desktop_runtime}") as h:
            await h.agent.handle_message(make_request(message="stream_all", workdir=workspace_dir, base_session_id=f"exp_{tag}"))
            res = h.controller.events("result")
            assert len(res) == 1 and res[0][1] == "Updated hello.py." and not res[0][2].get("is_error")


@pytest.mark.asyncio
@pytest.mark.parametrize(("auth_mode", "required_method"), [("gemini-api-key", "gemini-api-key"), ("agent-platform", "agent-platform")])
async def test_post_initialize_authenticate_for_adapter_and_native_sessions(tmp_path: Path, auth_mode: str, required_method: str) -> None:
    workdir, shared = tmp_path / "repo", FakeSessions()
    workdir.mkdir()
    cfg_kw = {"auth_mode": auth_mode, "api_key": "secret-test-key"} if required_method == "gemini-api-key" else {"auth_mode": auth_mode, "gcp_project": "test-proj", "gcp_location": "us-central1"}

    async with make_agent_harness(tmp_path, workdir=workdir, sessions=shared, server_config={"requireAuthMethod": required_method}, name=f"auth-{auth_mode}", **cfg_kw) as h1:
        await h1.agent.handle_message(make_request(message="stream_all", workdir=workdir))
        assert h1.controller.events("result")[0][1] == "Updated hello.py." and not h1.controller.events("result")[0][2].get("is_error")
        shim, agy_cfg = h1.shim, h1.agy_cfg

    async with make_agent_harness(tmp_path, workdir=workdir, sessions=shared, cli_path=shim, name=f"auth2-{auth_mode}", **cfg_kw) as h2:
        await h2.agent.handle_message(make_request(message="recall", workdir=workdir))
        assert "stream_all" in h2.controller.events("result")[0][1]

    listed = await asyncio.to_thread(make_native_provider(cli_path=str(shim), config=agy_cfg).list_metadata, str(workdir))
    assert len(listed) == 1 and listed[0].native_session_id == "sess-1" and listed[0].locator["title"] == "Update greeting"

    async with make_agent_harness(tmp_path, workdir=workdir, cli_path=shim, auth_mode="oauth-personal", name=f"unauth-{auth_mode}") as h_bad:
        await h_bad.agent.handle_message(make_request(message="hello", workdir=workdir, base_session_id="unauth"))
        assert "needs you to sign in" in h_bad.controller.events("notify")[0][1]
    assert await asyncio.to_thread(make_native_provider(cli_path=str(shim), config=antigravity_config(shim, auth_mode="oauth-personal")).list_metadata, str(workdir)) == []


@pytest.mark.asyncio
async def test_model_and_dependent_effort_applied_in_order_and_fails_explicitly(tmp_path: Path) -> None:
    async with make_agent_harness(tmp_path, record_rpc=True) as h:
        await h.agent.handle_message(make_request(message="hello", workdir=h.workdir, model=None))
        assert h.launches() == [] and "No Antigravity model selected" in h.controller.events("notify")[0][1] and h.controller.events("result")[0][2].get("is_error") is True

        h.controller.emitted.clear()
        ok_req = make_request(message="hello", workdir=h.workdir, model="model-beta", effort="high")
        await h.agent.handle_message(ok_req)
        assert [(m["params"]["configId"], m["params"]["value"]) for m in h.rpcs("session/set_config_option")] == [("model", "model-beta"), ("thought_level", "high")]
        assert "model=model-beta" in h.controller.events("result")[0][1]
        sess = h.agent._sessions[ok_req.composite_session_id]
        assert (sess.current_model, sess.current_effort) == ("model-beta", "high") and next(o for o in sess.config_options if o["id"] == "thought_level")["currentValue"] == "high"

        prompts_before = len(h.rpcs("session/prompt"))
        for model, effort, expected in (("nonexistent-model", None, "nonexistent-model"),):
            h.controller.emitted.clear()
            await h.agent.handle_message(make_request(message="hello", workdir=h.workdir, model=model, effort=effort))
            assert expected in h.controller.events("notify")[0][1] and h.controller.events("result")[0][2].get("is_error") is True
        assert len(h.rpcs("session/prompt")) == prompts_before
        h.controller.emitted.clear()
        adjusted = make_request(message="hello", workdir=h.workdir, model="model-beta", effort="ultra-invalid")
        await h.agent.handle_message(adjusted)
        assert adjusted.context.platform_specific["run_route"] == {"model": "model-beta", "reasoning_effort": "medium"}
        assert not h.controller.events("result")[0][2].get("is_error")
        assert "uses reasoning effort" in h.controller.events("notify")[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage,effort,reason", [
    ("model", None, "model_mismatch"),
    ("effort", "high", "effort_mismatch"),
    ("effort_model", "high", "model_mismatch"),
])
async def test_selection_rejects_contradictory_config_receipts(stage, effort, reason):
    calls = []

    class Client:
        async def session_set_config_option(self, _sid, cid, value):
            calls.append((cid, value))
            model = "model-beta" if stage == "model" or stage == "effort_model" and cid == "thought_level" else "model-alpha"
            return {"configOptions": make_model_config_options(model=model, effort="low", snake_case=stage == "effort")}

    with pytest.raises(AntigravityModelSelectionError) as exc:
        await apply_model_and_effort(Client(), "sess-1", make_model_config_options(model="model-beta", effort="low"), model="model-alpha", effort=effort)
    assert exc.value.reason == reason
    assert calls == [("model", "model-alpha")] + ([] if stage == "model" else [("thought_level", "high")])


@pytest.mark.asyncio
async def test_clearing_effort_override_resets_native_thought_level_on_reused_runtime(tmp_path: Path) -> None:
    async with make_agent_harness(tmp_path, record_rpc=True, name="effort-reset") as h:
        req1 = make_request(message="turn-1", workdir=h.workdir, model="model-alpha", effort="high")
        await h.agent.handle_message(req1)
        sess = h.agent._sessions[req1.composite_session_id]
        assert (sess.current_model, sess.current_effort, sess.default_efforts.get("model-alpha")) == ("model-alpha", "high", "medium")

        before = len(h.rpcs("session/set_config_option"))
        await h.agent.handle_message(make_request(message="turn-2", workdir=h.workdir, model="model-alpha", effort=None))
        assert len(h.launches()) == 1 and [(m["params"]["configId"], m["params"]["value"]) for m in h.rpcs("session/set_config_option")[before:]] == [("thought_level", "medium")]
        assert sess.current_effort is None and next(o for o in sess.config_options if o["id"] == "thought_level")["currentValue"] == "medium"

        after = len(h.rpcs("session/set_config_option"))
        await h.agent.handle_message(make_request(message="turn-3", workdir=h.workdir, model="model-alpha", effort=None))
        assert len(h.launches()) == 1 and len(h.rpcs("session/set_config_option")) == after


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target_model", "default_effort", "behavior", "expected_calls", "expected_error", "expected_default"),
    [
        ("model-alpha", "medium", "apply", [("thought_level", "medium")], None, "medium"),
        ("model-alpha", "medium", "reject", [("thought_level", "medium")], "effort_rejected", None),
        ("model-alpha", "medium", "stay_high", [("thought_level", "medium")], "effort_mismatch", None),
        ("model-alpha", None, "reset_medium", [("model", "model-alpha")], None, "medium"),
        ("model-alpha", None, "advertise_default", [("model", "model-alpha"), ("thought_level", "medium")], None, "medium"),
        ("model-alpha", None, "stay_high", [("model", "model-alpha")], "effort_reset_unavailable", None),
        ("model-beta", None, "stay_high", [("model", "model-beta")], "effort_reset_unavailable", None),
        ("model-beta", None, "reset_medium", [("model", "model-beta")], None, "medium"),
    ],
)
async def test_apply_model_and_effort_clear_override_unit_contracts(
    target_model: str, default_effort: str | None, behavior: str, expected_calls: list[tuple[str, Any]], expected_error: str | None, expected_default: str | None
) -> None:
    calls: list[tuple[str, Any]] = []

    class _StubClient:
        async def session_set_config_option(self, _sid: str, cid: str, val: Any) -> dict[str, Any]:
            calls.append((cid, val))
            if behavior == "reject":
                raise AcpRpcError(-32602, "effort reset rejected")
            if behavior == "apply":
                return {"configOptions": make_model_config_options(effort=str(val))}
            if behavior == "reset_medium":
                return {"configOptions": make_model_config_options(model=str(val), effort="medium")}
            if behavior == "advertise_default":
                return {"configOptions": make_model_config_options(effort="high" if cid == "model" else str(val), default_effort="medium")}
            return {"configOptions": make_model_config_options(model=str(val) if cid == "model" else "model-alpha", effort="high")}

    opts = make_model_config_options(model="model-alpha", effort="high")
    kw: dict[str, Any] = dict(model=target_model, effort=None, current_model="model-alpha", current_effort="high", **({"default_effort": default_effort} if default_effort else {}))
    if expected_error is not None:
        with pytest.raises(AntigravityModelSelectionError) as exc:
            await apply_model_and_effort(_StubClient(), "sess-1", opts, **kw)  # type: ignore[arg-type]
        assert exc.value.reason == expected_error and calls == expected_calls
    else:
        applied = await apply_model_and_effort(_StubClient(), "sess-1", opts, **kw)  # type: ignore[arg-type]
        assert calls == expected_calls and (applied.model, applied.effort, applied.default_effort) == (target_model, None, expected_default)


@pytest.mark.asyncio
@pytest.mark.parametrize("return_empty", [False, True])
async def test_partial_selection_failure_without_notification_reapplies_model_and_effort(tmp_path: Path, return_empty: bool) -> None:
    async with make_agent_harness(tmp_path, name=f"partial-sel-{return_empty}") as h:
        peer, set_calls, prompt_states, mismatch_next = {"model": "model-alpha", "thought_level": "medium"}, [], [], False
        warm = make_request(message="say:warm", workdir=h.workdir)
        await h.agent.handle_message(warm)
        sess = h.agent._sessions[warm.composite_session_id]

        def _opts() -> list[dict[str, Any]]:
            return make_model_config_options(model=peer["model"], effort=peer["thought_level"], effort_choices=("low", "medium") if peer["model"] == "model-beta" else ("low", "medium", "high"))

        async def _set_opt(_sid: str, cid: str, val: Any) -> dict[str, Any]:
            nonlocal mismatch_next
            set_calls.append((cid, val))
            if cid == "model":
                peer["model"] = str(val)
            elif cid == "thought_level":
                if peer["model"] == "model-beta":
                    raise AcpRpcError(-32602, "native effort change rejected")
                if mismatch_next:
                    mismatch_next = False
                    peer["thought_level"] = "low"
                    return {"configOptions": _opts()}
                peer["thought_level"] = str(val)
            return {} if return_empty else {"configOptions": _opts()}

        async def _prompt(*_pa: Any, **_pkw: Any) -> dict[str, Any]:
            prompt_states.append((peer["model"], peer["thought_level"]))
            return {"stopReason": "end_turn"}

        sess.client.session_set_config_option, sess.client.session_prompt = _set_opt, _prompt  # type: ignore[method-assign]

        async def _turn(msg: str, model: str, effort: str | None) -> Any:
            h.controller.emitted.clear()
            set_calls.clear()
            req = make_request(message=msg, workdir=h.workdir, model=model, effort=effort)
            await h.agent.handle_message(req)
            return req

        req1 = await _turn("t1", "model-alpha", None)
        sess = h.agent._sessions[req1.composite_session_id]
        assert prompt_states[-1] == ("model-alpha", "medium") and sess.current_model == "model-alpha"

        before = len(prompt_states)
        await _turn("t2", "model-beta", "ultra-invalid")
        assert set_calls == [("model", "model-beta"), ("thought_level", "medium")] and peer["model"] == "model-beta" and len(prompt_states) == before
        assert h.controller.events("result")[0][2].get("is_error") is True and sess.current_model is None and sess.selection_dirty is True

        await _turn("t3", "model-alpha", None)
        assert ("model", "model-alpha") in set_calls and prompt_states[-1] == ("model-alpha", "medium") and sess.selection_dirty is False

        await _turn("t4", "model-alpha", "high")
        before = len(prompt_states)
        await _turn("t5", "model-beta", "ultra-invalid" if return_empty else "high")
        assert set_calls == [("model", "model-beta"), ("thought_level", "medium")] and len(prompt_states) == before and sess.current_model is None and sess.current_effort == "high"

        await _turn("t6", "model-alpha", None)
        assert set_calls == [("model", "model-alpha"), ("thought_level", "medium")] and prompt_states[-1] == ("model-alpha", "medium")
        await _turn("t7", "model-alpha", None)
        assert set_calls == []

        mismatch_next = True
        before = len(prompt_states)
        await _turn("t8", "model-alpha", "high")
        assert set_calls == [("thought_level", "high")] and peer == {"model": "model-alpha", "thought_level": "low"} and len(prompt_states) == before and sess.selection_dirty is True

        await _turn("t9", "model-alpha", None)
        assert set_calls == [("model", "model-alpha"), ("thought_level", "medium")] and prompt_states[-1] == ("model-alpha", "medium")


@pytest.mark.asyncio
async def test_effort_reset_preserved_across_eviction_and_sqlite_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ensure_sqlite_state()
    workdir = tmp_path / "repo"
    workdir.mkdir()
    state_file, rpc_log = tmp_path / "restart-state.json", tmp_path / "restart-rpc.jsonl"
    shim = create_fake_agy_shim(tmp_path, state_file=state_file, launch_log=tmp_path / "restart-launches.jsonl", rpc_log=rpc_log, name="fake-agy-restart")

    loop_tid, db_tids = threading.get_ident(), []
    for attr in ("load_agent_session_metadata_entry", "save_agent_session_metadata_entry"):
        orig = getattr(agent_session_rows, attr)
        monkeypatch.setattr(agent_session_rows, attr, lambda *a, _o=orig, **kw: (db_tids.append(threading.get_ident()), _o(*a, **kw))[1])

    async with make_agent_harness(tmp_path, workdir=workdir, cli_path=shim, sessions=SessionsFacade(SessionsStore()), name="r1") as h1:
        req1 = make_request(message="t1", workdir=workdir, model="model-alpha", effort="high")
        await h1.agent.handle_message(req1)
        agent_session_id = str(req1.context.platform_specific["agent_session_id"])
        assert _peer_opt(state_file, "sess-1", "thought_level") == "high"

        await h1.agent._close_session(h1.agent._sessions[req1.composite_session_id], intentional=True, retire_activation=True)
        rpc_log.unlink(missing_ok=True)
        await h1.agent.handle_message(make_request(message="t2", workdir=workdir, model="model-alpha", effort=None))
        rpcs = read_jsonl(rpc_log)
        assert any(r.get("method") == "session/resume" for r in rpcs) and ("thought_level", "medium") in [(r["params"]["configId"], r["params"]["value"]) for r in rpcs if r.get("method") == "session/set_config_option"]
        assert _peer_opt(state_file, "sess-1", "thought_level") == "medium"

        await h1.agent.handle_message(make_request(message="t3", workdir=workdir, model="model-alpha", effort="high"))
        assert _peer_opt(state_file, "sess-1", "thought_level") == "high"

    assert read_session_row(agent_session_id)["metadata"]["antigravity_selection"] == {"native_session_id": "sess-1", "default_efforts": {"model-alpha": "medium"}, "current_effort": "high"}

    rpc_log.unlink(missing_ok=True)
    async with make_agent_harness(tmp_path, workdir=workdir, cli_path=shim, sessions=SessionsFacade(SessionsStore()), name="r2") as h2:
        await h2.agent.handle_message(make_request(message="t4", workdir=workdir, model="model-alpha", effort=None))
        assert not h2.controller.events("result")[0][2].get("is_error") and _peer_opt(state_file, "sess-1", "thought_level") == "medium"
        rpcs2 = read_jsonl(rpc_log)
        assert any(r.get("method") == "session/resume" for r in rpcs2) and ("thought_level", "medium") in [(r["params"]["configId"], r["params"]["value"]) for r in rpcs2 if r.get("method") == "session/set_config_option"]

    assert db_tids and all(tid != loop_tid for tid in db_tids)
    assert read_session_row(agent_session_id)["metadata"]["antigravity_selection"] == {"native_session_id": "sess-1", "default_efforts": {"model-alpha": "medium"}, "current_effort": None}


@pytest.mark.asyncio
async def test_unrecoverable_effort_override_after_eviction_and_restart_fails_explicitly(tmp_path: Path) -> None:
    ensure_sqlite_state()
    workdir = tmp_path / "repo"
    workdir.mkdir()
    state_file, rpc_log = tmp_path / "unrec-state.json", tmp_path / "unrec-rpc.jsonl"
    shim = create_fake_agy_shim(tmp_path, state_file=state_file, launch_log=tmp_path / "unrec-launches.jsonl", rpc_log=rpc_log, name="fake-agy-unrec")

    async def _assert_fails_reset(agent: AntigravityAgent, ctrl: FakeController, msg: str) -> None:
        rpc_log.unlink(missing_ok=True)
        ctrl.emitted.clear()
        req = make_request(message=msg, workdir=workdir, model="model-beta", effort=None)
        set_dispatch_phase(req.context, DISPATCH_PHASE_PREWRITE)
        await agent.handle_message(req)
        assert ctrl.events("result")[0][2].get("is_error") is True and prewrite_failure_evidence(req.context).get("reason") == "effort_reset_unavailable"
        rpcs = read_jsonl(rpc_log)
        assert any(r.get("method") == "session/resume" for r in rpcs) and not any(r.get("method") == "session/prompt" for r in rpcs)

    async with make_agent_harness(tmp_path, workdir=workdir, cli_path=shim, sessions=SessionsFacade(SessionsStore()), name="u1") as h1:
        await h1.agent.handle_message(make_request(message="t1", workdir=workdir, model="model-alpha", effort="high"))
        req2 = make_request(message="t2", workdir=workdir, model="model-beta", effort="high")
        await h1.agent.handle_message(req2)
        assert _peer_opt(state_file, "sess-1", "model") == "model-beta" and _peer_opt(state_file, "sess-1", "thought_level") == "high"
        await h1.agent._close_session(h1.agent._sessions[req2.composite_session_id], intentional=True, retire_activation=True)
        await _assert_fails_reset(h1.agent, h1.controller, "t3")

    async with make_agent_harness(tmp_path, workdir=workdir, cli_path=shim, sessions=SessionsFacade(SessionsStore()), name="u2") as h2:
        await _assert_fails_reset(h2.agent, h2.controller, "t4")


@pytest.mark.asyncio
async def test_streaming_updates_usage_permissions_and_single_turn_end(tmp_path: Path) -> None:
    async with make_agent_harness(tmp_path) as h:
        req = make_request(message="stream_all", workdir=h.workdir)
        await h.agent.handle_message(req)
        narr, tools, res = h.controller.events("assistant"), h.controller.events("toolcall"), h.controller.events("result")
        assert len(narr) == 1 and narr[0][1] == "planning edit" and narr[0][2].get("level") == "process"
        assert len(tools) == 1 and any("diff: hello.py" in tc[1] and "print('new')" in tc[1] for tc in tools)
        assert len(res) == 1 and res[0][1] == "Updated hello.py." and h.controller.token_notes == [(req.context, 1200)]

        for prompt, expected in (("request_permission", "permission:allow_once"), ("request_unknown", "unknown_req_error:-32601")):
            h.controller.emitted.clear()
            await h.agent.handle_message(make_request(message=prompt, workdir=h.workdir))
            assert h.controller.events("result")[0][1] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prompt", "expected_partial", "expected_subtype", "language"),
    [
        ("stop_reason:max_tokens", "partial:max_tokens", "error_max_turns", "en"),
        ("stop_reason:max_turn_requests", "partial:max_turn_requests", "error_max_turns", "en"),
        ("stop_reason:refusal", "partial:refusal", "error_during_execution", "en"),
        ("stop_reason:unexpected_custom", "partial:unexpected_custom", "error_during_execution", "en"),
        ("stop_reason_missing", "partial:missing", "error_during_execution", "en"),
        ("stop_reason:max_tokens", "partial:max_tokens", "error_max_turns", "zh"),
    ],
)
async def test_strict_stop_reason_settlement_preserves_partial_text_and_fails(tmp_path: Path, prompt: str, expected_partial: str, expected_subtype: str, language: str, monkeypatch) -> None:
    calls = []
    original = agy_agent_module.emit_backend_failure
    async def failure(*args, **kwargs):
        calls.append(args)
        return await original(*args, **kwargs)
    monkeypatch.setattr(agy_agent_module, "emit_backend_failure", failure)
    async with make_agent_harness(tmp_path, show_duration=True, language=language) as h:
        req = make_request(message=prompt, workdir=h.workdir)
        req.started_at -= 1.0
        await h.agent.handle_message(req)
        _, text, opts = h.controller.events("result")[0]
        assert len(calls) == 1  # The shared failure owner supplies the standard Retry affordance.
        assert expected_partial in h.controller.events("assistant")[0][1]
        assert opts.get("is_error") is True and opts.get("terminal_error")
        if language == "zh":
            assert "这次回复没有完成" in h.controller.events("notify")[0][1]
            assert opts["terminal_error"] == "Antigravity turn stopped incomplete (max_tokens)."


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["Half.", "\n".join(f"Point {n}." for n in range(1, 8))], ids=["short", "long"])
@pytest.mark.parametrize("raises", [False, True], ids=["cancelled", "fails_while_stopping"])
async def test_a_stopped_answer_leaves_no_half(tmp_path: Path, monkeypatch, said, raises) -> None:
    async with make_agent_harness(tmp_path) as h:
        if raises:
            wait = h.agent._wait_prompt_chain

            async def fail_after(turn):
                await wait(turn)
                raise RuntimeError("late failure")

            monkeypatch.setattr(h.agent, "_wait_prompt_chain", fail_after)
            # The Stop must not settle the Turn first: the late failure does.
            monkeypatch.setattr(h.agent, "_settle_turn_stopped", AsyncMock())
        request = make_request(message=f"say_then_wait:{said}", workdir=h.workdir)
        running = h.start_turn(request)
        await h.wait_for_signal(h.controller.token_noted, running)
        assert "".join(h.agent._sessions[request.composite_session_id].active_turn.reply_chunks) == said
        assert await h.agent.handle_stop(request) is True
        await asyncio.wait_for(running, 15)
        assert not h.controller.events("assistant")
        assert bool(h.controller.events("result")[0][2].get("is_error")) is raises


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_drain", [False, True])
async def test_handle_stop_and_mid_turn_crash_emit_single_terminal_and_recover(tmp_path: Path, monkeypatch, blocked_drain) -> None:
    monkeypatch.setattr(agy_agent_module, "_STOP_CANCEL_GRACE_SECONDS", 0.2)
    async with make_agent_harness(tmp_path) as h:
        stop_req = make_request(message="wait_cancel", workdir=h.workdir)
        turn_task = h.start_turn(stop_req)
        await h.wait_for_signal(h.controller.token_noted, turn_task)
        assert h.agent.runtime_has_active_turns()
        sess = h.agent._sessions[stop_req.composite_session_id]
        if blocked_drain:
            async def drain():
                await asyncio.Event().wait()
            monkeypatch.setattr(sess.client._process.stdin, "drain", drain)
        started = time.monotonic()
        assert await h.agent.handle_stop(stop_req) is True
        await asyncio.wait_for(turn_task, 2)
        assert time.monotonic() - started < 2
        if blocked_drain:
            assert not sess.client.is_alive and stop_req.composite_session_id not in h.agent._sessions
        assert len(h.controller.events("result")) == 1 and h.controller.events("result")[0][2]["output"].settled_by == SETTLED_BY_STOPPED

        h.controller.emitted.clear()
        crash_req = make_request(message="crash_mid_prompt", workdir=h.workdir)
        await h.agent.handle_message(crash_req)
        assert h.controller.events("assistant")[0][1] == "starting before crash"
        assert h.controller.events("assistant")[0][2]["level"] == "unfinished"
        assert h.controller.events("result")[0][2]["output"].metadata["process_ended"] is True
        assert h.controller.emitted[0][0] == "assistant"
        assert "simulated peer crash" in h.controller.events("notify")[0][1] or "exited with code 2" in h.controller.events("notify")[0][1]
        assert h.controller.events("result")[0][2].get("is_error") is True and crash_req.composite_session_id not in h.agent._sessions

        h.controller.emitted.clear()
        await h.agent.handle_message(make_request(message="recovered-ok", workdir=h.workdir))
        assert "echo:recovered-ok" in h.controller.events("result")[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "server_config", "missing_cli", "platform_specific", "expected_reason", "expected_sub", "forbidden_sub", "language"),
    [
        ("auth_new", {"requireAuth": True}, False, None, "auth_required", "needs you to sign in", None, "en"),
        ("auth_resume", {"requireAuth": True}, False, {"agent_session_target": {"id": "ses_existing", "agent_backend": "antigravity", "native_session_id": "sess-1"}}, "auth_required", "needs you to sign in", "Could not resume", "en"),
        ("cli_not_found", None, True, None, "cli_not_found", "CLI not found", None, "en"),
        ("auth_new", {"requireAuth": True}, False, None, "auth_required", "需要登录", None, "zh"),
        ("cli_not_found", None, True, None, "cli_not_found", "找不到 Antigravity CLI", None, "zh"),
    ],
)
async def test_prewrite_failures_classify_and_emit_single_error(
    tmp_path: Path, case_id: str, server_config: dict[str, Any] | None, missing_cli: bool, platform_specific: dict[str, Any] | None, expected_reason: str, expected_sub: str, forbidden_sub: str | None, language: str
) -> None:
    async with make_agent_harness(tmp_path, server_config=server_config, cli_path=(tmp_path / "does-not-exist-agy") if missing_cli else None, name=f"fake-agy-{case_id}", language=language) as h:
        req = make_request(message="hello", workdir=h.workdir, base_session_id=f"slack_{case_id}", platform_specific=platform_specific)
        set_dispatch_phase(req.context, DISPATCH_PHASE_PREWRITE)
        await h.agent.handle_message(req)
        assert prewrite_failure_evidence(req.context).get("reason") == expected_reason
        note = h.controller.events("notify")[0][1]
        assert expected_sub in note and h.controller.events("result")[0][2].get("is_error") is True
        if case_id == "auth_new" and language == "en":
            assert "authentication required" in note.lower()
        if forbidden_sub is not None:
            assert forbidden_sub not in note


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["en", "zh"])
async def test_missing_additional_directories_capability_refuses_turn_explicitly(tmp_path: Path, language: str) -> None:
    async with make_agent_harness(tmp_path, record_rpc=True, language=language, server_config={"agentCapabilities": make_acp_capabilities(additional_directories=False)}, name=f"no-add-{language}") as h:
        req = make_request(message="do not run without rules", workdir=h.workdir, model="model-alpha")
        req.vibe_agent_system_prompt = "STRICT AGENT INSTRUCTION: never run without this."
        set_dispatch_phase(req.context, DISPATCH_PHASE_PREWRITE)
        await h.agent.handle_message(req)
        methods = [r.get("method") for r in h.rpcs()]
        assert "initialize" in methods and not any(m in methods for m in ("session/new", "session/resume", "session/fork", "session/prompt"))
        assert h.agent._sessions == {} and "agy" in h.controller.events("notify")[0][1]
        assert prewrite_failure_evidence(req.context).get("reason") == "capability_missing"


@pytest.mark.asyncio
async def test_cross_process_resume_and_explicit_missing_resume_failure(tmp_path: Path) -> None:
    shared, workdir = FakeSessions(), tmp_path / "repo"
    workdir.mkdir()
    async with make_agent_harness(tmp_path, workdir=workdir, sessions=shared, name="resume") as h1:
        req1 = make_request(message="first-turn-marker", workdir=workdir)
        await h1.agent.handle_message(req1)
        assert shared.get_agent_session_mapping(req1.session_key, "antigravity", req1.base_session_id) == "sess-1"

    async with make_agent_harness(tmp_path, workdir=workdir, sessions=shared, name="resume") as h2:
        await h2.agent.handle_message(make_request(message="recall", workdir=workdir))
        res_text = h2.controller.events("result")[0][1]
        assert "first-turn-marker" in res_text and str(h2.rules_dir) in res_text

        h2.controller.emitted.clear()
        await h2.agent.handle_message(
            make_request(message="hello", workdir=workdir, base_session_id="slack_999.9", platform_specific={"agent_session_target": {"id": "ses_missing", "agent_backend": "antigravity", "native_session_id": "sess-does-not-exist"}})
        )
        assert h2.controller.events("notify")[0][1] == f"❌ {i18n_t('error.chatNotOpened', 'en', backend='Antigravity')}" and h2.controller.events("result")[0][2].get("is_error") is True
        assert list(json.loads(h2.state_file.read_text(encoding="utf-8"))["sessions"].keys()) == ["sess-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize("found, key", [
    ("nothing", "vibeyAgent.error.historyUnreadable"),
    ("the file", "error.chatNotOpened"),
    ("no folder", "error.chatNotOpened"),
    ("another home", "vibeyAgent.error.historyUnreadable"),
    ("a slow disk", "error.chatNotOpened"),
    ("a closed folder", "error.chatNotOpened"),
])
async def test_a_refused_resume_says_whether_the_conversation_is_gone(tmp_path: Path, monkeypatch, caplog, found, key, language) -> None:
    from core import folder_health

    native, home, looks = "3463e325-69b1-443a-b21f-12110a971f73", tmp_path / "home", []
    folder = home / ".gemini" / "antigravity-cli" / "conversations"
    if found != "no folder":
        folder.mkdir(parents=True)
    if found == "the file":
        (folder / f"{native}.db").touch()
    if found == "another home":  # Avibe's own home has the file, the home of this start does not.
        other = tmp_path / "other" / ".gemini" / "antigravity-cli" / "conversations"
        other.mkdir(parents=True)
        (other / f"{native}.db").touch()
        monkeypatch.setenv("HOME", str(tmp_path / "other"))
    build = agy_agent_module.build_antigravity_env
    monkeypatch.setattr(agy_agent_module, "build_antigravity_env", lambda *a, **k: {
        **build(*a, **k), "HOME": str(home), "USERPROFILE": str(home)})
    read = folder_health.read_folder

    async def look(root, operation, **kwargs):
        if Path(root) != folder:
            return await read(root, operation, **kwargs)
        looks.append(root)
        if found == "a slow disk":
            raise folder_health.FolderTimeout(str(root), started=True)
        if found == "a closed folder":
            raise PermissionError("closed")
        return await read(root, operation, **kwargs)

    monkeypatch.setattr(folder_health, "read_folder", look)

    async def refused(_client, session_id, *_args, **_kwargs):
        raise AcpRpcError(-32603, f"Failed to read session {session_id}; retry, or load it with session/load")

    monkeypatch.setattr(agy_agent_module.AcpClient, "session_resume", refused)
    async with make_agent_harness(tmp_path, record_rpc=True) as h:
        h.agent.config.language = language
        await h.agent.handle_message(make_request(message="a healthy start", workdir=h.workdir))
        assert not looks and h.controller.events("result")[0][2].get("is_error") is not True
        h.controller.emitted.clear()
        req = make_request(message="hello", workdir=h.workdir, base_session_id="slack_999.9", platform_specific={
            "agent_session_target": {"id": "ses_there", "agent_backend": "antigravity", "native_session_id": native}})
        set_dispatch_phase(req.context, DISPATCH_PHASE_PREWRITE)
        await h.agent.handle_message(req)
        # Antigravity's own words name an internal call and an internal id: they stand in the log alone.
        assert [event[1] for event in h.controller.events("notify")] == [f"❌ {i18n_t(key, language, backend='Antigravity')}"]
        (ended,) = h.controller.events("result")
        assert ended[2]["terminal_error"] == "Antigravity could not open the conversation of this chat"  # A Run's error, a letter.
        assert looks == [folder] and f"Failed to read session {native}" in caplog.text
        assert prewrite_failure_evidence(req.context).get("reason") == "native_session_not_found"
        assert len(h.rpcs("session/new")) == 1  # Only the healthy one: no empty conversation in its place.


@pytest.mark.asyncio
async def test_a_connection_that_breaks_during_resume_is_tried_again_like_any_start(tmp_path: Path, monkeypatch) -> None:
    async def broken(*_args, **_kwargs):
        raise agy_agent_module.AcpTransportError("ACP connection closed")

    monkeypatch.setattr(agy_agent_module.AcpClient, "session_resume", broken)
    async with make_agent_harness(tmp_path) as h:
        req = make_request(message="hello", workdir=h.workdir, platform_specific={"agent_session_target": {
            "id": "ses_there", "agent_backend": "antigravity", "native_session_id": "sess-there"}})
        set_dispatch_phase(req.context, DISPATCH_PHASE_PREWRITE)
        await h.agent.handle_message(req)
        # Neither given back as not sent nor held for the person: the ordinary retry of an unwritten input takes it.
        assert prewrite_failure_evidence(req.context) == {}
        assert "ACP connection closed" in h.controller.events("notify")[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog", ["missing", "empty", "reduced"])
@pytest.mark.parametrize("recovers", [True, False])
async def test_catalog_refresh_before_first_prompt(tmp_path: Path, monkeypatch, catalog, recovers) -> None:
    options = make_model_config_options()
    options[0]["options"] = [] if catalog == "empty" else [{"value": "model-alpha"}]
    incomplete = [] if catalog == "missing" else options
    if recovers:
        # Only the first transport sees a bad snapshot. The real stdio peer
        # retains the full catalog for the resume and subsequent selection.
        new = agy_agent_module.AcpClient.session_new

        async def cold_snapshot(client, *args, **kwargs):
            return {**await new(client, *args, **kwargs), "configOptions": incomplete}

        monkeypatch.setattr(agy_agent_module.AcpClient, "session_new", cold_snapshot)
    config = {} if recovers else {"configOptions": incomplete}
    async with make_agent_harness(tmp_path, record_rpc=True, server_config=config) as h:
        req = make_request(message="send once", workdir=h.workdir, model="model-beta", effort="high")
        set_dispatch_phase(req.context, DISPATCH_PHASE_PREWRITE)
        await h.agent.handle_message(req)
        assert len(h.launches()) == 2
        assert len(h.rpcs("session/new")) == 1
        assert [rpc["params"]["sessionId"] for rpc in h.rpcs("session/resume")] == ["sess-1"]
        writes = [(rpc["params"]["configId"], rpc["params"]["value"]) for rpc in h.rpcs("session/set_config_option")]
        (result,) = h.controller.events("result")
        if recovers:
            assert writes == [("model", "model-beta"), ("thought_level", "high")]
            (prompt,) = h.rpcs("session/prompt")
            assert prompt["params"]["sessionId"] == "sess-1"
            assert prompt["params"]["prompt"][0]["text"] == "send once"
            assert "model=model-beta" in result[1] and not h.controller.events("notify")
        else:
            assert not writes and not h.rpcs("session/prompt")
            assert result[2].get("is_error") is True and len(h.controller.events("notify")) == 1
            reason = "model_unsupported" if catalog == "reduced" else "model_option_unavailable"
            assert prewrite_failure_evidence(req.context).get("reason") == reason


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["timeout", "different_session"])
async def test_catalog_refresh_fails_closed(tmp_path: Path, monkeypatch, fault) -> None:
    resume = agy_agent_module.AcpClient.session_resume
    stalled = asyncio.Event()

    async def bad_resume(client, *args, **kwargs):
        response = await resume(client, *args, **kwargs)
        if fault == "timeout":
            try:
                await asyncio.Event().wait()
            finally:
                stalled.set()
        return {**response, "sessionId": "unrelated", "configOptions": make_model_config_options()}

    monkeypatch.setattr(agy_agent_module.AcpClient, "session_resume", bad_resume)
    monkeypatch.setattr(agy_agent_module, "_CATALOG_REFRESH_TIMEOUT_SECONDS", 3.0)
    async with make_agent_harness(tmp_path, record_rpc=True, server_config={"configOptions": []}) as h:
        req = make_request(message="never-send", workdir=h.workdir)
        set_dispatch_phase(req.context, DISPATCH_PHASE_PREWRITE)
        await asyncio.wait_for(h.agent.handle_message(req), timeout=12)
        assert stalled.is_set() == (fault == "timeout")
        assert len(h.rpcs("session/new")) == len(h.rpcs("session/resume")) == 1
        assert not h.rpcs("session/set_config_option") and not h.rpcs("session/prompt")
        assert not h.agent._sessions
        assert len(h.controller.events("notify")) == len(h.controller.events("result")) == 1
        assert prewrite_failure_evidence(req.context).get("reason") == "model_option_unavailable"


@pytest.mark.asyncio
async def test_missing_model_option_on_resume_retries_once_and_recovers_next_turn(tmp_path: Path) -> None:
    async with make_agent_harness(tmp_path, record_rpc=True) as h:
        first = make_request(message="original", workdir=h.workdir)
        await h.agent.handle_message(first)
        await h.agent._close_session(h.agent._sessions[first.composite_session_id])

        # A cold resume finds the conversation but cannot fetch the model catalog.
        healthy = h.state_file.read_text(encoding="utf-8")
        state = json.loads(healthy)
        state["sessions"]["sess-1"]["configOptions"] = []
        h.state_file.write_text(json.dumps(state), encoding="utf-8")
        failed = make_request(message="never-send", workdir=h.workdir)
        set_dispatch_phase(failed.context, DISPATCH_PHASE_PREWRITE)
        await h.agent.handle_message(failed)
        assert prewrite_failure_evidence(failed.context).get("reason") == "model_option_unavailable"
        assert "Antigravity returned no selectable models. This turn did not start." in h.controller.events("notify")[-1][1]
        assert "did not advertise" not in h.controller.events("notify")[-1][1]
        assert len(h.rpcs("session/resume")) == 2
        assert len(h.rpcs("session/prompt")) == 1  # Only the original.

        h.state_file.write_text(healthy, encoding="utf-8")
        await h.agent.handle_message(make_request(message="next-turn", workdir=h.workdir))
        assert len(h.launches()) == 4  # New, incomplete resume, retry, next turn.
        assert [rpc["params"]["sessionId"] for rpc in h.rpcs("session/resume")] == ["sess-1"] * 3
        _, prompt = h.rpcs("session/prompt")
        assert prompt["params"]["sessionId"] == "sess-1"
        assert prompt["params"]["prompt"][0]["text"] == "next-turn"


@pytest.mark.asyncio
async def test_caller_context_session_stable_reuse_replacement_and_sibling_isolation(tmp_path: Path) -> None:
    async with make_agent_harness(tmp_path) as h:
        req_b = make_request(message="sibling-marker", workdir=h.workdir, base_session_id="slack_sibling_B", session_key="slack::channel::CB")
        await h.agent.handle_message(req_b)
        sib_pid, sib_native = h.agent._sessions[req_b.composite_session_id].client._process.pid, h.agent._sessions[req_b.composite_session_id].native_session_id

        req1 = make_request(message="turn-1", workdir=h.workdir, user_id="U1", message_id="M1")
        await h.agent.handle_message(req1)
        sess_a = h.agent._sessions[req1.composite_session_id]
        pid1, native_a = sess_a.client._process.pid, sess_a.native_session_id
        assert pid1 != sib_pid and native_a != sib_native and AVIBE_RUN_ID_ENV not in h.launches()[-1]["env"] and len(h.launches()) == 2

        h.controller.emitted.clear()
        await h.agent.handle_message(make_request(message="recall", workdir=h.workdir, user_id="U2", message_id="M3", platform_specific={"task_execution_id": "run_42", "task_trigger_kind": "agent_run", "source_kind": "agent"}))
        pid3 = h.agent._sessions[req1.composite_session_id].client._process.pid
        assert pid3 == pid1 and h.agent._sessions[req1.composite_session_id].native_session_id == native_a
        assert AVIBE_RUN_ID_ENV not in h.launches()[-1]["env"] and AVIBE_CALLER_SOURCE_ENV not in h.launches()[-1]["env"]
        assert "turn-1" in h.controller.events("result")[0][1]

        h.controller.emitted.clear()
        await h.agent.handle_message(make_request(message="recall", workdir=h.workdir, platform="avibe", user_id="remote:sub-alice", message_id="M4", platform_specific={"message_metadata": {"resource_user_context": {"sub": "sub-alice", "role": "member"}}}))
        pid4 = h.agent._sessions[req1.composite_session_id].client._process.pid
        assert pid4 != pid3 and json.loads(h.launches()[-1]["env"][AVIBE_CALLER_RESOURCE_CONTEXT_ENV]) == {"role": "member", "sub": "sub-alice"}

        assert h.agent._sessions[req_b.composite_session_id].client._process.pid == sib_pid and h.agent._sessions[req_b.composite_session_id].client.is_alive
        h.controller.emitted.clear()
        await h.agent.handle_message(make_request(message="recall", workdir=h.workdir, base_session_id="slack_sibling_B", session_key="slack::channel::CB"))
        sib_reply = h.controller.events("result")[0][1]
        assert "sibling-marker" in sib_reply and "turn-1" not in sib_reply


def test_rules_rendering_splits_over_24k_and_skips_unchanged_rewrite(tmp_path: Path) -> None:
    rules_base, project_dir = tmp_path / "avibe-rules", tmp_path / "user-project"
    project_dir.mkdir()
    large = "\n\n".join(f"## Section {i}\n{('Rule line: follow Avibe conventions strictly. ' * 20).strip()}" for i in range(60))
    assert len(large.encode("utf-8")) > MAX_RULE_FILE_BYTES * 2

    first = render_session_rules("sess-key:repo", large, base_dir=rules_base)
    assert first.written is True and len(first.directories) >= 3
    assert all((Path(d) / "AGENTS.md").is_file() and len((Path(d) / "AGENTS.md").read_bytes()) <= MAX_RULE_FILE_BYTES and Path(d).is_relative_to(rules_base) for d in first.directories)

    rendered = (Path(first.directories[0]) / "AGENTS.md").read_text(encoding="utf-8")
    assert "Do not create Antigravity native automations, sidecars" not in rendered
    assert rendered.startswith("## Section 0\n")

    mtimes = {d: (Path(d) / "AGENTS.md").stat().st_mtime_ns for d in first.directories}
    second = render_session_rules("sess-key:repo", large, base_dir=rules_base)
    assert second.written is False and second.digest == first.digest and second.directories == first.directories and {d: (Path(d) / "AGENTS.md").stat().st_mtime_ns for d in second.directories} == mtimes

    capped = render_session_rules("sess-key:capped", "\n".join(f"Line {i}: " + ("x" * 100) for i in range(1200)), base_dir=rules_base)
    assert sum((Path(d) / "AGENTS.md").stat().st_size for d in capped.directories) <= MAX_RULE_TOTAL_BYTES
    assert all((Path(d) / "AGENTS.md").stat().st_size <= MAX_RULE_FILE_BYTES for d in capped.directories) and list(project_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_antigravity_wechat_omits_quick_replies_prompt(tmp_path: Path) -> None:
    async with make_agent_harness(tmp_path) as h:
        req = make_request(message="hi", workdir=h.workdir, platform="wechat")
        await h.agent.handle_message(req)
        rendered = "\n".join(
            path.read_text(encoding="utf-8") for path in sorted(h.agent._rules_base_dir.rglob("AGENTS.md"))
        )
        assert "## Quick-reply buttons" not in rendered


@pytest.mark.asyncio
async def test_pre_tool_use_hook_enforces_policy_and_unattributable_permission_rejected(tmp_path: Path) -> None:
    rules_base, workspace = tmp_path / "avibe-rules", tmp_path / "workspace"
    workspace.mkdir()
    first = render_session_rules("sess-hook:repo", "Follow Avibe rules.", base_dir=rules_base)
    primary = Path(first.directories[0])
    hooks_json, hook_script = primary / ".agents" / "hooks.json", primary / ".agents" / "avibe_tool_policy_hook.py"
    assert first.written is True and hooks_json.is_file() and hook_script.is_file()

    entry = json.loads(hooks_json.read_text(encoding="utf-8"))["avibe-tool-policy"]["PreToolUse"][0]
    hook_cmd = entry["hooks"][0]["command"]
    assert str(hook_script.resolve()) in hook_cmd and set(ALWAYS_SESSION_ONLY_TOOL_NAMES) <= set(entry["matcher"].split("|"))

    def _run_hook(raw_input: str) -> dict[str, Any]:
        return json.loads(subprocess.run(hook_cmd, shell=True, cwd=str(workspace), input=raw_input, text=True, capture_output=True, check=True).stdout)

    assert {"run_workflow", "swarm"} <= set(entry["matcher"].split("|"))
    for tool in ("schedule", "invoke_subagent", "define_subagent", "Workflow", "run_workflow", "swarm"):
        out = _run_hook(json.dumps({"hookEventName": "PreToolUse", "toolCall": {"id": "t1", "name": tool, "args": {}}}))
        assert out["decision"] == "deny" and out["reason"] == check_tool_call(tool, {}).reason
    for tool in ("read_file", "run_command", "grep_search", "manage_subagents", "send_message"):
        assert _run_hook(json.dumps({"hookEventName": "PreToolUse", "toolCall": {"id": "t2", "name": tool, "args": {}}})) == {"decision": "allow"}
    assert _run_hook("{not-valid-json") == {"decision": "allow"}

    mtimes = (hooks_json.stat().st_mtime_ns, hook_script.stat().st_mtime_ns)
    assert render_session_rules("sess-hook:repo", "Follow Avibe rules.", base_dir=rules_base).written is False and (hooks_json.stat().st_mtime_ns, hook_script.stat().st_mtime_ns) == mtimes
    assert list(workspace.iterdir()) == [] and not (Path.home() / ".gemini").exists()
    empty_rules = render_session_rules("sess-empty:repo", "", base_dir=rules_base)
    assert empty_rules.written is True and (Path(empty_rules.directories[0]) / ".agents" / "hooks.json").is_file()

    agy_cfg = antigravity_config("agy")
    agent = AntigravityAgent(FakeController(app_config(agy_cfg)), agy_cfg, rules_base_dir=rules_base)
    active_session = SimpleNamespace(
        native_session_id="sess-1",
        retired=False,
        active_turn=SimpleNamespace(native_session_id="sess-1", settled=False, cancelled=False),
    )
    opts = [{"optionId": "allow_once", "kind": "allow_once"}, {"optionId": "reject_once", "kind": "reject_once"}]
    active_session.spec = SimpleNamespace(command=("agy", "acp", "--dangerously-skip-permissions"))
    params = {"sessionId": "sess-1", "toolCall": {"toolCallId": "tc", "title": "Edit config file"}, "options": opts}
    assert await agent._handle_server_request(active_session, "session/request_permission", params) == {"outcome": {"outcome": "selected", "optionId": "allow_once"}}
    for bad in ({**params, "toolCall": {}}, {**params, "options": []}, {**params, "sessionId": "wrong"}, {**params, "options": [{"optionId": "m", "kind": "mystery"}]}):
        with pytest.raises(AcpRpcError) as error:
            await agent._handle_server_request(active_session, "session/request_permission", bad)
        assert error.value.code == -32602
    active_session.active_turn = None
    assert await agent._handle_server_request(active_session, "session/request_permission", params) == {"outcome": {"outcome": "cancelled"}}


@pytest.mark.asyncio
async def test_idle_eviction_respects_runtime_ownership_and_renewal(tmp_path: Path) -> None:
    ownership = FakeOwnershipProvider(blocks_reclamation=True)
    async with make_agent_harness(tmp_path, ownership=ownership) as h:
        req = make_request(message="hello", workdir=h.workdir)
        await h.agent.handle_message(req)
        session = h.agent._sessions[req.composite_session_id]
        session.last_activity = time.monotonic() - 120.0

        assert await h.agent.evict_idle_transports(10.0) == 0 and session.client.is_alive
        ownership.blocks_reclamation = False
        assert await h.agent.evict_idle_transports(10.0) == 1 and not session.client.is_alive and session.activation is not None and not h.controller.runtime_activation.is_current(session.activation)

        await h.agent.handle_message(req)
        session2 = h.agent._sessions[req.composite_session_id]
        await h.agent.renew_runtime(antigravity_config(h.shim, idle_timeout_seconds=300), config_save=True)
        await h.agent.reap_runtime_generations()
        assert req.composite_session_id in h.agent._sessions

        await h.agent.renew_runtime(antigravity_config(h.shim, auth_mode="oauth-business"), config_save=True)
        await h.agent.reap_runtime_generations()
        assert req.composite_session_id not in h.agent._sessions and not session2.client.is_alive


@pytest.mark.asyncio
async def test_sibling_runtime_isolation_and_running_agents_end(tmp_path: Path) -> None:
    # These peers run concurrently; this test needs no cross-process resume store.
    async with make_agent_harness(tmp_path, server_config={"inMemoryState": True}) as h:
        req_a = make_request(message="hello-a", workdir=h.workdir, base_session_id="slack_thread_A", session_key="slack::channel::C1")
        req_b = make_request(message="hello-b", workdir=h.workdir, base_session_id="slack_thread_B", session_key="slack::channel::C2")
        await asyncio.gather(h.agent.handle_message(req_a), h.agent.handle_message(req_b))

        sess_a, sess_b = h.agent._sessions[req_a.composite_session_id], h.agent._sessions[req_b.composite_session_id]
        assert sess_a.client._process.pid != sess_b.client._process.pid and sess_a.activation != sess_b.activation and sess_a.spec.rules_dirs != sess_b.spec.rules_dirs
        texts = [text for _, text, _ in h.controller.events("result")]
        assert any("echo:hello-a" in t for t in texts) and any("echo:hello-b" in t for t in texts) and h.agent.runtime_activation_identity_for_request(req_a) == sess_a.activation

        override_key = f"slack_override_key:{h.workdir}"
        req_ov = make_request(message="hello-override", workdir=h.workdir, base_session_id="slack_thread_override", session_key="slack::channel::C3", platform_specific={"backend_composite_session_id": override_key})
        await h.agent.handle_message(req_ov)
        assert "echo:hello-override" in h.controller.events("result")[-1][1]
        sess_ov = h.agent._sessions[override_key]
        assert h.agent.runtime_activation_identity_for_request(req_ov) == sess_ov.activation
        assert _resolve_live_state(h.controller, backend="antigravity", session_id=None, composite_key=override_key, base_session_id="slack_thread_override") == "idle"
        await sess_ov.client.close()
        assert _resolve_live_state(h.controller, backend="antigravity", session_id=None, composite_key=override_key, base_session_id="slack_thread_override") is None
        assert "slack_thread_override" not in {r["base_session_id"] for r in snapshot_running_agents(h.controller)["agents"] if r["backend"] == "antigravity"}
        await h.agent.end_session("slack_thread_override")

        assert h.agent.runtime_activation_identity_for_session_binding(session_anchor="slack_thread_A", workdir=str(h.workdir)) == sess_a.activation
        assert len(h.agent.runtime_ownership_snapshots() or ()) == 2
        agy_rows = [r for r in snapshot_running_agents(h.controller)["agents"] if r["backend"] == "antigravity"]
        assert {r["base_session_id"] for r in agy_rows} == {"slack_thread_A", "slack_thread_B"} and all(r["state"] == "idle" and isinstance(r["pid"], int) for r in agy_rows)

        ended = await end_running_agent(h.controller, backend="antigravity", state="idle", base_session_id="slack_thread_A")
        assert ended["ok"] is True and ended["process_killed"] is True and req_a.composite_session_id not in h.agent._sessions and sess_b.client.is_alive
        assert await h.agent.clear_sessions("slack::channel::C2") == 1 and not sess_b.client.is_alive


@pytest.mark.asyncio
async def test_pre_tool_text_flushes_as_narration_before_end_turn_without_duplication(tmp_path: Path) -> None:
    async with make_agent_harness(tmp_path, name="pre-tool-narration") as h:
        paused_after_tool = asyncio.Event()
        resume_prompt = asyncio.Event()
        warm = make_request(message="say:warm", workdir=h.workdir)
        await h.agent.handle_message(warm)
        sess = h.agent._sessions[warm.composite_session_id]
        h.controller.emitted.clear()

        async def _scripted_prompt(sid: str, _blocks: Any, **_pkw: Any) -> dict[str, Any]:
            await h.agent._handle_notification(
                sess,
                "session/update",
                {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Checking files"}}},
            )
            await h.agent._handle_notification(
                sess,
                "session/update",
                {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": " before edit."}}},
            )
            await h.agent._handle_notification(
                sess,
                "session/update",
                {"sessionId": sid, "update": {"sessionUpdate": "tool_call", "toolCallId": "tc-1", "title": "Read file", "kind": "read", "status": "in_progress"}},
            )
            paused_after_tool.set()
            await resume_prompt.wait()
            await h.agent._handle_notification(
                sess, "session/update",
                {"sessionId": sid, "update": {"sessionUpdate": "tool_call_update", "toolCallId": "tc-1", "status": "completed"}},
            )
            await h.agent._handle_notification(
                sess,
                "session/update",
                {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Final answer after tool."}}},
            )
            return {"stopReason": "end_turn"}

        sess.client.session_prompt = _scripted_prompt  # type: ignore[method-assign]

        turn_task = h.start_turn(make_request(message="multi-step", workdir=h.workdir))
        await h.wait_for_signal(paused_after_tool, turn_task)

        # Pre-tool narration is immediate; the single tool row waits for completion.
        assert [(kind, text) for kind, text, _ in h.controller.emitted] == [
            ("assistant", "Checking files before edit."),
        ]
        assert h.controller.events("assistant")[0][2].get("level") is None
        assert h.controller.events("result") == []

        resume_prompt.set()
        await turn_task

        results = h.controller.events("result")
        assert len(results) == 1
        assert results[0][1] == "Final answer after tool."
        assert "Checking files" not in results[0][1]


def test_format_tool_activity_renders_real_diff_hunk_preview() -> None:
    from modules.agents.acp.events import AcpDiffBlock, AcpToolCallUpdate

    def _render(old_text: str | None, new_text: str) -> str:
        update = AcpToolCallUpdate(
            session_id="sess-1",
            kind="tool_call_update",
            tool_call_id="tc-diff",
            title="Edit file",
            tool_kind="edit",
            status="completed",
            raw_input=None,
            raw_output=None,
            content=(),
            diffs=(AcpDiffBlock(path="app.py", old_text=old_text, new_text=new_text, raw={}),),
            locations=(),
            raw={},
        )
        text, _ = acp_runtime_module._format_tool_activity(update, {"title": "Edit file", "status": "completed"})
        return text

    changed = _render("# header\nold\n", "# header\nnew\n")
    assert "- old" in changed and "+ new" in changed
    assert "- # header" not in changed and "+ # header" not in changed

    new_file = _render(None, "l1\nl2\nl3\nl4\nl5\n")
    assert "+ l1" in new_file and "+ l4" in new_file and "+ l5" not in new_file

    identical = _render("# same\nline2\n", "# same\nline2\n")
    assert identical.splitlines() == ["Edit file (completed)", "diff: app.py"]

    long_line = "x" * 240
    truncated = _render("a\n", f"a\n{long_line}\n")
    plus_lines = [line for line in truncated.splitlines() if line.startswith("+ ")]
    assert len(plus_lines) == 1 and plus_lines[0].endswith("...") and len(plus_lines[0][2:]) <= 200


def test_format_tool_activity_displays_paths_lexically_without_filesystem_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    from modules.agents.acp.activity import _readable_tool_path
    from modules.agents.acp.events import AcpToolCallUpdate

    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("tool path formatting must not touch the filesystem")

    update = AcpToolCallUpdate(
        session_id="sess-1",
        kind="tool_call_update",
        tool_call_id="tc-paths",
        title="File /workspace/proj/src/../src/app.py",
        tool_kind="read",
        status="completed",
        raw_input=None,
        raw_output=None,
        content=(),
        diffs=(),
        locations=(
            {"path": "/workspace/proj/lib/util.py", "line": 12},
            {"path": "../outside/readme.md", "line": 3},
            {"path": "/workspace/proj2/sibling.py", "line": 7},
        ),
        raw={},
    )

    with monkeypatch.context() as mp:
        mp.setattr(Path, "resolve", _forbid)
        mp.setattr(os.path, "realpath", _forbid)
        mp.setattr(os, "stat", _forbid)
        mp.setattr(os, "lstat", _forbid)
        mp.setattr(os, "getcwd", _forbid)

        samples = [
            _readable_tool_path("src/../src/app.py", "/workspace/proj/"),
            _readable_tool_path("/workspace/proj/dir/file.py", "/workspace/proj"),
            _readable_tool_path("/workspace/proj", "/workspace/proj"),
            _readable_tool_path("../other/notes.md", "/workspace/proj"),
            _readable_tool_path("/workspace/proj2/secret.py", "/workspace/proj"),
            _readable_tool_path("/etc/a/../hosts", "/workspace/proj"),
            _readable_tool_path("sub/file.py", None),
        ]
        rendered, title = acp_runtime_module._format_tool_activity(
            update,
            {
                "cwd": "/workspace/proj/",
                "title": update.title,
                "status": "completed",
                "locations": update.locations,
            },
        )

    assert samples == [
        "src/app.py",
        "dir/file.py",
        ".",
        "/workspace/other/notes.md",
        "/workspace/proj2/secret.py",
        "/etc/hosts",
        "sub/file.py",
    ]
    assert title == "File src/app.py"
    assert rendered.splitlines() == [
        "File src/app.py (completed)",
        "lib/util.py:12",
        "/workspace/outside/readme.md:3",
        "/workspace/proj2/sibling.py:7",
    ]


@pytest.mark.asyncio
async def test_large_diff_preview_is_bounded_and_offloaded_off_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop_tid = threading.get_ident()
    observed_tids: list[int] = []
    orig_format = acp_runtime_module._format_tool_activity

    def _spy_format(update: Any, state: dict[str, Any]) -> tuple[str, str]:
        observed_tids.append(threading.get_ident())
        return orig_format(update, state)

    monkeypatch.setattr(acp_runtime_module, "_format_tool_activity", _spy_format)

    async with make_agent_harness(tmp_path) as h:
        started = time.monotonic()
        await h.agent.handle_message(make_request(message="large_diff", workdir=h.workdir))
        assert time.monotonic() - started < 2.0
        assert len(observed_tids) == 1 and observed_tids[0] != loop_tid
        tool_events = h.controller.events("toolcall")
        assert len(tool_events) == 1
        assert tool_events[0][1].splitlines() == [
            "Edit big file (completed)", "diff: big.py", "- value = 'old'", "+ value = 'new'",
        ]

    repeated = "repeat = 1\n" * 20_000
    # Distant edits spanning 40,000+ lines stay bounded by _DIFF_PREVIEW_COMPARE_WINDOW.
    span_started = time.monotonic()
    from modules.agents.acp.activity import _format_diff_preview_lines

    span_preview = _format_diff_preview_lines(
        f"first_old\n{repeated}{repeated}last_old\n",
        f"first_new\n{repeated}{repeated}last_new\n",
    )
    assert time.monotonic() - span_started < 2.0
    assert span_preview == ["- first_old", "+ first_new"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("language", "expected_guidance"),
    [
        ("en", "Run `agy` once in a terminal, follow its prompts, then retry"),
        ("zh", "请在终端运行一次 `agy`，按提示完成后再重试"),
    ],
)
async def test_verification_required_reply_fails_turn_and_normal_verification_prose_succeeds(
    tmp_path: Path, language: str, expected_guidance: str
) -> None:
    from core.agent_auth_service import classify_auth_error

    verification_banner = "\n⚠ Verification Required\n"
    normal_prose = "Verification required: run the tests before merging the google branch"
    title_backfills: list[str] = []

    async with make_agent_harness(tmp_path, language=language, name=f"verify-req-{language}") as h:
        h.agent._maybe_backfill_session_title = lambda _req, sid: title_backfills.append(sid)
        await h.agent.handle_message(make_request(message="say:" + verification_banner, workdir=h.workdir))
        results = h.controller.events("result")
        notes = h.controller.events("notify")
        assert len(results) == 1 and results[0][2].get("is_error") is True
        assert not any(not opts.get("is_error") for _, _, opts in results)
        diagnostic = results[0][2].get("terminal_error") or ""
        assert "verification required" in diagnostic.lower()
        assert classify_auth_error("antigravity", diagnostic) is True
        assert len(notes) == 1 and expected_guidance in notes[0][1]
        assert "Verification Required" in notes[0][1]
        assert title_backfills == []

        h.controller.emitted.clear()
        await h.agent.handle_message(make_request(message="say:" + normal_prose, workdir=h.workdir))
        ok_results = h.controller.events("result")
        assert len(ok_results) == 1
        assert ok_results[0][1] == normal_prose
        assert not ok_results[0][2].get("is_error")
        assert h.controller.events("notify") == []
        assert len(title_backfills) == 1


_CLI_ERROR_MESSAGES = [
    "Third-party quota reached. Please switch to Gemini models or upgrade your "
    "subscription to increase your limits. Resets in 83h32m16s.",
    "Individual quota reached. Please upgrade your subscription to increase your "
    "limits. Resets in 1h55m45s.",
    "User location is not supported for the API use.",
    "This service has been disabled in this account for violation of Terms of Service. "
    "Please submit an appeal to continue using this product.",
    "Agent execution terminated due to error.",
]
# Known phrases seen only in the agy binary/changelog; covered frame-only.
_CLI_ERROR_MESSAGES_FRAME_ONLY = [
    "You have exhausted your quota on this model.",
    "Your AI credits balance is too low to continue.",
    "Your prepaid balance is insufficient.",
]


def _cli_error_frame(message: str) -> str:
    return f"\n\u26a0 {message}\n"


async def _run_scripted_chunks(h, chunks: list[str]) -> None:
    """Run one turn whose reply is exactly these agent_message_chunk updates, then end_turn."""
    warm = make_request(message="say:warm", workdir=h.workdir)
    await h.agent.handle_message(warm)
    sess = h.agent._sessions[warm.composite_session_id]

    async def _scripted_prompt(sid: str, _blocks: Any, **_pkw: Any) -> dict[str, Any]:
        for part in chunks:
            await h.agent._handle_notification(
                sess,
                "session/update",
                {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": part}}},
            )
        return {"stopReason": "end_turn"}

    sess.client.session_prompt = _scripted_prompt  # type: ignore[method-assign]
    h.controller.emitted.clear()
    await h.agent.handle_message(make_request(message="scripted-turn", workdir=h.workdir))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "preamble"),
    [
        *[(m, []) for m in _CLI_ERROR_MESSAGES + _CLI_ERROR_MESSAGES_FRAME_ONLY],
        *[(m, ["Let me check ", "the repo."]) for m in _CLI_ERROR_MESSAGES],
    ],
)
async def test_cli_error_step_frame_fails_turn_with_verbatim_message(
    tmp_path: Path, message: str, preamble: list[str]
) -> None:
    title_backfills: list[str] = []
    async with make_agent_harness(tmp_path, name="cli-error-step") as h:
        h.agent._maybe_backfill_session_title = lambda _req, sid: title_backfills.append(sid)
        await _run_scripted_chunks(h, [*preamble, _cli_error_frame(message)])

        results = h.controller.events("result")
        assert len(results) == 1 and results[0][2].get("is_error") is True
        assert results[0][2].get("terminal_error") == message
        assert [text for _k, text, _o in h.controller.events("notify")] == [f"❌ Antigravity error: {message}"]
        narrations = [text for _k, text, _o in h.controller.events("assistant")]
        assert narrations == (["Let me check the repo."] if preamble else [])
        assert title_backfills[1:] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chunks",
    [
        # Frame split across chunks: not the CLI's single error-step chunk.
        ["\n\u26a0 User location is not supported ", "for the API use.\n"],
        # Frame followed by further output: the turn went on.
        [_cli_error_frame("User location is not supported for the API use."), "Retried and done."],
        # Warning without the CLI's newline framing.
        ["\u26a0 User location is not supported for the API use."],
        # Model prose quoting a notice mid-reply.
        [f"The CLI printed:{_cli_error_frame('Individual quota reached.')}so we wait."],
        # Normal reply quoting the account-disabled phrase.
        [
            "If you see 'This service has been disabled in this account for violation of "
            "Terms of Service', submit an appeal."
        ],
        # Correctly framed, but no known Antigravity error phrase.
        [_cli_error_frame("Heads up: this file is large.")],
    ],
    ids=["split", "followed", "unframed", "quoted", "quoted-account-disabled", "unknown-phrase"],
)
async def test_cli_error_lookalikes_succeed_as_ordinary_reply(tmp_path: Path, chunks: list[str]) -> None:
    async with make_agent_harness(tmp_path, name="cli-error-negative") as h:
        await _run_scripted_chunks(h, chunks)
        results = h.controller.events("result")
        assert len(results) == 1 and not results[0][2].get("is_error")
        assert results[0][1] == "".join(chunks)
        assert h.controller.events("notify") == []


async def _start_steer_chain(h):
    req = make_request(message="STEER_CHAIN", workdir=h.workdir, platform_specific={"turn_token": "logical-1"})
    target = ActiveSteerTarget(req.composite_session_id, "logical-1", req.context, req, h.agent)
    # Exercise the same synchronous identity lookup that on_native_start performs.
    observed = []
    h.controller.agent_service.mark_runtime_turn_started = lambda *_a, **_kw: observed.append(h.agent.steering_native_turn_id(target))
    task = h.start_turn(req)
    await h.wait_for_signal(h.controller.token_noted, task)
    session = h.agent._sessions[req.composite_session_id]
    return req, target, task, session, observed


def _chain_steer(h, target, *, native_id=None, attempt_id="attempt-B", **kwargs):
    return SteerRequest(
        target_session_id="ses_1", expected_logical_turn_id=target.logical_turn_id,
        expected_native_turn_id=native_id or h.agent.steering_native_turn_id(target) or "missing",
        text="also include BANANA", attempt_id=attempt_id, **kwargs,
    )


async def _chain_control(session, action, **kwargs):
    await session.client.send_request("test/steer", {"sessionId": session.native_session_id, "action": action, **kwargs})


_WORD = {"sessionUpdate": "agent_message_chunk", "messageId": "step-1", "content": {"type": "text", "text": "old "}}
_CLOSED = {"sessionUpdate": "usage_update", "used": 100, "size": 128000, "_meta": {"antigravity": {"turnUsage": {"inputTokens": 10}}}}
_TOOL = {"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "sleep", "status": "in_progress"}
_DONE = {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed"}


@pytest.mark.asyncio
async def test_what_came_before_the_words_does_not_speak_of_them(tmp_path, monkeypatch):
    """An update can wait long for its turn here: the one before it is being shown. The words are written meanwhile."""
    from modules.agents.acp import parse_session_update
    from modules.agents.antigravity.agent import _Joined

    taken = []
    monkeypatch.setattr("modules.agents.antigravity.agent.taken_into_the_turn", taken.append)
    async with make_agent_harness(tmp_path) as h:
        _, _, task, session, _ = await _start_steer_chain(h)
        turn = session.active_turn
        turn.running.clear()

        def says(number, update):
            turn.note_read(parse_session_update({"sessionId": "s", "update": update}), number)
            return list(taken)

        says(1, _CLOSED), says(2, _TOOL)
        turn.joined.append(_Joined(("dlv_a",), received=4))  # Its tool has ended already, and the next request writes: 3 and 4 wait here.
        assert says(3, _DONE) == says(4, _WORD) == says(5, _WORD) == says(6, _CLOSED) == []
        assert says(7, _WORD) == [("dlv_a",)] and turn.joined == []
        await _chain_control(session, "finish")
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("before, after, read_at", [
    # What the real agy 1.6.7 said (2026-12-31), and at which of its updates its model has had the words.
    pytest.param([_CLOSED, _TOOL], [_DONE, _WORD, _CLOSED], 1, id="a tool ran"),
    pytest.param([_WORD], [_WORD, _WORD, _CLOSED, _WORD, _CLOSED], 3, id="it was writing"),
    pytest.param([], [_WORD, _CLOSED, _WORD, _CLOSED], 2, id="it was thinking"),
    pytest.param([], [_CLOSED, _TOOL, _DONE, _WORD, _CLOSED], 3, id="it was thinking, and then took a tool"),
    pytest.param([_CLOSED, _TOOL, _DONE], [_WORD, _CLOSED, _WORD], 2, id="its tool had just ended"),
    pytest.param([_CLOSED, _TOOL], [_DONE, _CLOSED, {**_TOOL, "toolCallId": "t2"}], 1, id="the next request says no word"),
    pytest.param([_WORD], [_WORD, {**_CLOSED, "_meta": None}, _WORD], None, id="an agy that names no tokens"),
    pytest.param([_TOOL], [_DONE, _WORD, _WORD], None, id="such a one, and a tool ran"),
])
async def test_what_joins_a_turn_is_read_with_the_request_after_it(tmp_path, monkeypatch, before, after, read_at):
    taken = []
    monkeypatch.setattr("modules.agents.antigravity.agent.taken_into_the_turn", lambda ids: taken.append(tuple(ids)))
    async with make_agent_harness(tmp_path) as h:
        _, target, task, session, _ = await _start_steer_chain(h)
        turn = session.active_turn
        turn.running.clear()  # The stand-in has a tool of its own at work.

        async def says(update):
            await h.agent._handle_notification(session, "session/update", {"sessionId": session.native_session_id, "update": update})

        for update in before:
            await says(update)
        assert (await h.agent.steer_active_turn(_chain_steer(h, target, input_ids=("dlv_a", "dlv_b")), target)).outcome == SteerOutcome.ACCEPTED
        assert taken == []
        read = []
        for at, update in enumerate(after):
            await says(update)
            read += [at] * (len(taken) - len(read))
        assert read == ([] if read_at is None else [read_at]) and taken == [("dlv_a", "dlv_b")] * len(read)
        await _chain_control(session, "finish")
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("steer_count", [1, 2])
async def test_native_steer_chain_accepts_without_settling_superseded_prompt(tmp_path, steer_count):
    from core.agent_input import AgentInputMetadata
    from modules.im.base import FileAttachment

    caps = make_acp_capabilities()
    caps["promptCapabilities"]["audio"] = True
    async with make_agent_harness(tmp_path, record_rpc=True, server_config={"agentCapabilities": caps}) as h:
        h.controller.config.include_user_info = True
        req, target, task, session, observed = await _start_steer_chain(h)
        request = _chain_steer(h, target, input_metadata=AgentInputMetadata(user_name="Owner", user_id="owner"), files=(
            FileAttachment(name="voice.wav", mimetype="audio/wav", content=b"voice"),
            FileAttachment(name="pic.png", mimetype="image/png", content=b"image-bytes"),
        ))
        receipt = await h.agent.steer_active_turn(request, target)
        assert receipt.outcome == SteerOutcome.ACCEPTED
        assert observed == [request.expected_native_turn_id] and observed[0]
        assert h.agent.steering_native_turn_id(target) == observed[0]
        assert not task.done() and h.controller.events("result") == []
        prompts = h.rpcs("session/prompt")
        assert len(prompts) == 2
        assert prompts[-1]["params"]["sessionId"] == session.native_session_id
        blocks = prompts[-1]["params"]["prompt"]
        assert "Owner" in blocks[0]["text"] and "also include BANANA" in blocks[0]["text"]
        assert blocks[-2] == {"type": "audio", "data": "dm9pY2U=", "mimeType": "audio/wav"}
        assert blocks[-1] == {"type": "image", "data": "aW1hZ2UtYnl0ZXM=", "mimeType": "image/png"}
        if steer_count == 2:
            again = await h.agent.steer_active_turn(_chain_steer(h, target, attempt_id="attempt-C"), target)
            assert again.outcome == SteerOutcome.ACCEPTED
            assert h.agent.steering_native_turn_id(target) == observed[0]
            assert not task.done() and h.controller.events("result") == []
        await _chain_control(session, "finish")
        await task
        assert len(h.controller.events("result")) == 1
        assert h.controller.events("result")[0][1] == "FIRST BANANA"
        assert len(h.controller.events("toolcall")) == 1
        assert h.controller.token_notes == [(req.context, 100), (req.context, 150)]
        assert h.agent.steering_native_turn_id(target) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["absent", "settled", "mismatch"])
async def test_native_steer_without_matching_active_chain_does_not_write(tmp_path, state):
    async with make_agent_harness(tmp_path, record_rpc=True) as h:
        if state == "absent":
            req = make_request(message="hello", workdir=h.workdir)
            target = ActiveSteerTarget(req.composite_session_id, "turn-1", req.context, req, h.agent)
            assert h.agent.steering_native_turn_id(target) is None
            receipt = await h.agent.steer_active_turn(_chain_steer(h, target), target)
            rec = await h.agent.reconcile_steer_attempt(SteerReconcileRequest("ses_1", "turn-1", "native-1", "att-1"), target)
            assert (rec.outcome, rec.reason) == (SteerOutcome.UNKNOWN, "attempt_not_found")
        else:
            _, target, task, session, _ = await _start_steer_chain(h)
            request = _chain_steer(h, target, native_id="wrong-chain" if state == "mismatch" else None)
            if state == "settled":
                await _chain_control(session, "finish")
                await task
            receipt = await h.agent.steer_active_turn(request, target)
            if state == "mismatch":
                await _chain_control(session, "finish")
                await task
        assert receipt.outcome == (SteerOutcome.REFUSED if state == "mismatch" else SteerOutcome.NOT_ACTIVE)
        if state == "mismatch":
            assert receipt.reason == "native_turn_mismatch"
        assert len(h.rpcs("session/prompt")) == (0 if state == "absent" else 1)


@pytest.mark.asyncio
async def test_stop_steered_chain_settles_once_and_late_superseded_error_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_agent_module, "_STEER_RECEIPT_TIMEOUT_SECONDS", 0.05, raising=False)
    async with make_agent_harness(tmp_path, server_config={"deferSteerReceipt": True}) as h:
        req, target, task, session, _ = await _start_steer_chain(h)
        receipt = await h.agent.steer_active_turn(_chain_steer(h, target), target)
        assert receipt.outcome == SteerOutcome.UNKNOWN
        assert await h.agent.handle_stop(req)
        await task
        results = list(h.controller.events("result"))
        assert len(results) == 1 and results[0][2]["output"].settled_by == SETTLED_BY_STOPPED
        await _chain_control(session, "late_error")
        assert h.controller.events("result") == results
        assert h.agent.steering_native_turn_id(target) is None


@pytest.mark.asyncio
async def test_unknown_steer_reconciles_receipt_without_resending_even_after_settlement(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_agent_module, "_STEER_RECEIPT_TIMEOUT_SECONDS", 0.05, raising=False)
    async with make_agent_harness(tmp_path, record_rpc=True, server_config={"deferSteerReceipt": True}) as h:
        _, target, task, session, _ = await _start_steer_chain(h)
        request = _chain_steer(h, target)
        receipt = await h.agent.steer_active_turn(request, target)
        assert receipt.outcome == SteerOutcome.UNKNOWN
        reconcile = SteerReconcileRequest(request.target_session_id, request.expected_logical_turn_id, request.expected_native_turn_id, request.attempt_id)
        assert (await h.agent.reconcile_steer_attempt(reconcile, target)).outcome == SteerOutcome.UNKNOWN
        await _chain_control(session, "receipt")
        assert (await h.agent.reconcile_steer_attempt(reconcile, target)).outcome == SteerOutcome.ACCEPTED
        assert not task.done() and h.controller.events("result") == []
        # Retrying an attempt id observes its evidence instead of resending the text.
        assert (await h.agent.steer_active_turn(request, target)).outcome == SteerOutcome.ACCEPTED
        await _chain_control(session, "finish")
        await task
        assert h.agent.reconciliation_steer_target(reconcile) == target
        assert (await h.agent.reconcile_steer_attempt(reconcile, target)).outcome == SteerOutcome.ACCEPTED
        assert len(h.rpcs("session/prompt")) == 2


@pytest.mark.asyncio
async def test_tool_activity_emits_one_row_with_command_output_and_readable_path(tmp_path):
    async with make_agent_harness(tmp_path) as h:
        await h.agent.handle_message(make_request(message="tool_details", workdir=h.workdir))
        rows = h.controller.events("toolcall")
        assert len(rows) == 2
        assert "printf hello" in rows[0][1] and "hello" in rows[0][1] and "exit 0" in rows[0][1]
        assert len(rows[0][1]) < 1600
        assert "../" not in rows[1][1]
        assert str((h.workdir / "../outside.md").resolve()) in rows[1][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("efforts,expected", [(("low", "medium", "high"), "high"), ((), None)])
async def test_model_effort_maps_to_offered_level_or_runs_without_thinking(efforts, expected):
    options = [{"id": "model", "category": "model", "currentValue": "model-beta", "options": [{"value": "model-beta"}]}]
    if efforts:
        options.append({"id": "thought_level", "category": "thought_level", "currentValue": "medium", "options": [{"value": level} for level in efforts]})
    class Peer:
        async def session_set_config_option(self, sid, option_id, value):
            assert option_id == "thought_level" and value == expected
            return {}
    applied = await apply_model_and_effort(Peer(), "sid", options, model="model-beta", effort="xhigh", current_model="model-beta", default_effort=None)
    assert applied.effort == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("steered", [False, True])
@pytest.mark.parametrize("reply_after_stop", [False, True])
async def test_complete_latest_reply_wins_concurrent_stop(tmp_path, steered, reply_after_stop):
    async with make_agent_harness(tmp_path, server_config={"completeOnCancel": True, "completionTextOnCancel": "finished answer" if reply_after_stop else None}) as h:
        req, target, task, session, _ = await _start_steer_chain(h)
        if steered:
            assert (await h.agent.steer_active_turn(_chain_steer(h, target), target)).outcome == SteerOutcome.ACCEPTED
        if not reply_after_stop:
            await _chain_control(session, "chunk", text="finished answer")
        assert await h.agent.handle_stop(req)
        await task
        results = h.controller.events("result")
        assert len(results) == 1 and results[0][1] == "finished answer"
        assert results[0][2]["output"].settled_by != SETTLED_BY_STOPPED


@pytest.mark.asyncio
async def test_consecutive_harness_deliveries_reuse_session_process_and_keep_run_in_prompt(tmp_path):
    from dataclasses import fields
    from core.agent_input import AgentInputMetadata, harness_label

    async with make_agent_harness(tmp_path, record_rpc=True) as h:
        session = None
        for index, (run_id, source) in enumerate((("run-first", "agent"), ("run-second", "agent"), ("run-third", "callback"))):
            payload = {
                "agent_session_id": "ses_same",
                "agent_session_target": {"id": "ses_same", "agent_backend": "antigravity", "native_session_id": session.native_session_id if session else None},
                "task_execution_id": run_id, "task_trigger_kind": "agent_run", "source_kind": source,
                "source_actor": "ses_sender", "source_session_id": "ses_sender",
                "turn_token": f"turn-{index}", "agent_runtime_turn_token": f"runtime-{index}",
                "message_delivery_id": f"delivery-{index}",
            }
            req = make_request(message="first" if not session else "recall", workdir=h.workdir, platform="avibe",
                               base_session_id="avibe_proj:run-anchor", session_key="avibe::project::proj", message_id=f"message-{index}", platform_specific=payload)
            req.input_metadata = AgentInputMetadata(harness_source=harness_label(payload))
            if session:
                desired, _, _ = await h.agent._build_launch(req, runtime_key=session.runtime_key, resolved_model="model-alpha")
                differences = [field.name for field in fields(desired) if getattr(session.spec, field.name) != getattr(desired, field.name)]
                env_changes = {key: (dict(session.spec.caller_env).get(key), dict(desired.caller_env).get(key)) for key in set(dict(session.spec.caller_env)) | set(dict(desired.caller_env)) if dict(session.spec.caller_env).get(key) != dict(desired.caller_env).get(key)}
            await h.agent.handle_message(req)
            current = h.agent._sessions[h.agent.runtime_turn_key(req)]
            if session:
                assert current is session, {"spec_differences": differences, "caller_env_changes": env_changes}
            session = current
            assert session.client.is_alive and not session.retired
            if source != "callback":
                assert run_id in h.rpcs("session/prompt")[-1]["params"]["prompt"][0]["text"]
        assert len(h.launches()) == 1 and len(h.rpcs("session/new")) == 1 and not h.rpcs("session/resume")
        assert AVIBE_RUN_ID_ENV not in h.launches()[0]["env"]
        assert AVIBE_CALLER_SOURCE_ENV not in h.launches()[0]["env"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["cwd", "auth", "rules", "renewal", "backend_config"])
async def test_genuine_launch_input_changes_replace_same_key_runtime(tmp_path, change):
    async with make_agent_harness(tmp_path, auth_mode="gemini-api-key", api_key="test-key") as h:
        req = make_request(message="first", workdir=h.workdir)
        await h.agent.handle_message(req)
        first = h.agent._sessions[req.composite_session_id]
        next_req = make_request(message="recall", workdir=h.workdir)
        if change == "cwd":
            directory = tmp_path / "different-cwd"
            directory.mkdir()
            next_req.working_path = str(directory)
        elif change == "auth":
            h.agy_cfg.api_key = "different-test-key"
        elif change == "rules":
            next_req.vibe_agent_system_prompt = "Use the revised project instructions."
        elif change == "renewal":
            await h.agent.renew_runtime(h.agy_cfg)
        else:
            await h.agent.renew_runtime(antigravity_config(h.shim, auth_mode="gemini-api-key", api_key="test-key", base_url="https://new.example.test/v1"), config_save=True)
        await h.agent.handle_message(next_req)
        second = h.agent._sessions[req.composite_session_id]
        assert second.client is not first.client and len(h.launches()) == 2
        assert first.retired and not first.client.is_alive
        assert second.native_session_id == first.native_session_id


@pytest.mark.asyncio
async def test_antigravity_refusal_retries_once_when_nothing_shown_and_uses_plain_copy(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from vibe.i18n import t as i18n_t

    async with make_agent_harness(tmp_path, language="zh", name="refusal-retry", record_rpc=True) as h:
        with caplog.at_level(logging.INFO, logger="modules.agents.antigravity.agent"):
            await h.agent.handle_message(make_request(message="refuse_once_then_answer", workdir=h.workdir))
        assert len(h.rpcs("session/prompt")) == 2
        assert h.controller.events("notify") == []
        res = h.controller.events("result")
        assert len(res) == 1 and res[0][1] == "answered after retry" and not res[0][2].get("is_error")
        assert any("Antigravity refused a request; sending it once more" in r.getMessage() for r in caplog.records)
        assert any("Antigravity refusal retry answered" in r.getMessage() for r in caplog.records)

        h.controller.emitted.clear()
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="modules.agents.antigravity.agent"):
            await h.agent.handle_message(make_request(message="refuse_always_empty", workdir=h.workdir))
        assert len(h.rpcs("session/prompt")) == 4  # 2 earlier + 2 (initial + 1 retry)
        expected = i18n_t("error.antigravityTurnRefused", "zh")
        assert h.controller.events("notify")[0][1] == f"❌ {expected}"
        assert h.controller.events("result")[0][2].get("is_error") is True
        assert h.controller.events("result")[0][2].get("terminal_error") == expected
        assert h.controller.events("result")[0][2]["output"].metadata.get("error_kind") == "refusal"
        assert any("Antigravity refusal retry refused again" in r.getMessage() for r in caplog.records)

        # Partial text already produced -> never silently retry.
        h.controller.emitted.clear()
        await h.agent.handle_message(make_request(message="stop_reason:refusal", workdir=h.workdir))
        assert len(h.rpcs("session/prompt")) == 5  # +1 only, no retry
        assert "partial:refusal" in h.controller.events("assistant")[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("teardown_kind", ["end_session", "clear_sessions"])
async def test_session_lock_preserves_exclusion_across_teardown_and_queued_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, teardown_kind: str
) -> None:
    """Queued reopen and late request for the same key do not launch duplicate processes after teardown."""
    async with make_agent_harness(tmp_path, name=f"lock-{teardown_kind}") as h:
        req_a = make_request(message="m1", workdir=h.workdir, base_session_id="base_a", session_key="sk_a")
        req_b = make_request(message="m2", workdir=h.workdir, base_session_id="base_b", session_key="sk_b")
        key_a = h.agent.runtime_turn_key(req_a)

        await h.agent.handle_message(req_a)
        if h.agent._background_tasks:
            await asyncio.wait_for(asyncio.gather(*list(h.agent._background_tasks)), timeout=5.0)
        s1 = h.agent._sessions[key_a]

        close_entered, release_close = asyncio.Event(), asyncio.Event()
        reopen_started, release_reopen = asyncio.Event(), asyncio.Event()
        lock_hits = [asyncio.Event(), asyncio.Event()]
        hit_idx = 0
        gate_next_start = False

        orig_close = s1.client.close

        async def _gated_close() -> None:
            close_entered.set()
            await asyncio.wait_for(release_close.wait(), timeout=5.0)
            await orig_close()

        orig_start = agy_agent_module.AcpClient.start

        async def _gated_start(client_self: Any) -> None:
            nonlocal gate_next_start
            if gate_next_start:
                gate_next_start = False
                reopen_started.set()
                await asyncio.wait_for(release_reopen.wait(), timeout=5.0)
            await orig_start(client_self)

        monkeypatch.setattr(s1.client, "close", _gated_close)
        monkeypatch.setattr(agy_agent_module.AcpClient, "start", _gated_start)

        teardown_task = asyncio.create_task(
            h.agent.end_session(req_a.base_session_id)
            if teardown_kind == "end_session"
            else h.agent.clear_sessions(req_a.session_key)
        )
        await asyncio.wait_for(close_entered.wait(), timeout=5.0)

        orig_lock = h.agent._session_lock

        def _observed_lock(runtime_key: str) -> asyncio.Lock:
            nonlocal hit_idx
            if runtime_key == key_a and hit_idx < len(lock_hits):
                lock_hits[hit_idx].set()
                hit_idx += 1
            return orig_lock(runtime_key)

        monkeypatch.setattr(h.agent, "_session_lock", _observed_lock)

        reopen_task = asyncio.create_task(
            h.agent.handle_message(make_request(message="m2", workdir=h.workdir, base_session_id="base_a", session_key="sk_a"))
        )
        await asyncio.wait_for(lock_hits[0].wait(), timeout=5.0)

        gate_next_start = True
        release_close.set()
        await asyncio.wait_for(teardown_task, timeout=5.0)
        await asyncio.wait_for(reopen_started.wait(), timeout=5.0)

        late_task = asyncio.create_task(
            h.agent.handle_message(make_request(message="m3", workdir=h.workdir, base_session_id="base_a", session_key="sk_a"))
        )
        await asyncio.wait_for(lock_hits[1].wait(), timeout=5.0)

        # Independent runtime key still completes while key_a is activating.
        await asyncio.wait_for(h.agent.handle_message(req_b), timeout=5.0)

        release_reopen.set()
        await asyncio.wait_for(asyncio.gather(reopen_task, late_task), timeout=5.0)
        assert len(h.launches()) == 3  # S1(key_a) + S2(key_a) + S1(key_b); no duplicate activation


def _gate_im_emit(harness: Any, match_text: str = "Checking.") -> tuple[asyncio.Event, asyncio.Event]:
    entered, release = asyncio.Event(), asyncio.Event()
    original_emit = harness.controller.emit_agent_message

    async def _delayed_emit(context, kind, text, **kwargs):
        if kind == "assistant" and text == match_text:
            entered.set()
            await release.wait()
        return await original_emit(context, kind, text, **kwargs)

    harness.controller.emit_agent_message = _delayed_emit
    return entered, release


@pytest.mark.asyncio
async def test_steer_rejected_after_predecessor_wire_response_read_while_im_delivering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item #3: no steer write or ACCEPTED receipt once predecessor's wire response is read."""
    response_read = asyncio.Event()
    orig_dispatch = agy_agent_module.AcpClient._dispatch

    def _observe_dispatch(client_self: Any, msg: dict[str, Any]) -> None:
        orig_dispatch(client_self, msg)
        if "id" in msg and isinstance(msg.get("result"), dict) and msg["result"].get("stopReason") == "end_turn":
            response_read.set()

    monkeypatch.setattr(agy_agent_module.AcpClient, "_dispatch", _observe_dispatch)

    async with make_agent_harness(tmp_path, record_rpc=True, name="item3") as h:
        entered, release = _gate_im_emit(h)
        req = make_request(message="thought_then_answer", workdir=h.workdir, platform_specific={"turn_token": "t1"})
        target = ActiveSteerTarget(req.composite_session_id, "t1", req.context, req, h.agent)
        task = h.start_turn(req)
        try:
            await asyncio.wait_for(entered.wait(), timeout=5.0)
            await asyncio.wait_for(response_read.wait(), timeout=5.0)
            assert h.agent.steering_native_turn_id(target) is None
            receipt = await h.agent.steer_active_turn(
                SteerRequest("ses_1", "t1", "antigravity:sess-1:any", "say:second", attempt_id="B"),
                target,
            )
            assert receipt.outcome == SteerOutcome.NOT_ACTIVE
        finally:
            release.set()
        await task
        assert len(h.rpcs("session/prompt")) == 1
        assert [r[1] for r in h.controller.events("result")] == ["Original answer."]


@pytest.mark.asyncio
async def test_transport_eof_delivers_partial_output_in_order_and_omits_raw_stderr(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Items #4 and #12: EOF delivers partial output in order before one failure, omitting raw child stderr."""
    async with make_agent_harness(tmp_path, name="item4") as h:
        entered, release = _gate_im_emit(h)
        req = make_request(message="thought_then_crash", workdir=h.workdir)
        with caplog.at_level("WARNING"):
            task = h.start_turn(req)
            await asyncio.wait_for(entered.wait(), timeout=5.0)
            session = h.agent._sessions[h.agent.runtime_turn_key(req)]
            assert session.client._process is not None
            await asyncio.wait_for(session.client._process.wait(), timeout=5.0)
            release.set()
            await task

        emitted = [(kind, text, bool(kw.get("is_error"))) for kind, text, kw in h.controller.emitted]
        texts = [text for _, text, _ in emitted]
        assert "Checking." in texts
        assert "Partial answer before EOF." in texts
        error_rows = [row for row in emitted if row[2]]
        assert len(error_rows) == 1
        assert texts.index("Checking.") < texts.index("Partial answer before EOF.") < texts.index(error_rows[0][1])
        all_user_text = "\n".join(texts) + "\n" + "\n".join(
            str(item) for item in getattr(h.controller.im_client, "sent", [])
        )
        assert "ACP server exited with code 2" in caplog.text
        assert "INERT_STDERR_MARKER_7391" not in all_user_text
        assert "INERT_STDERR_MARKER_7391" not in caplog.text


@pytest.mark.asyncio
async def test_completed_read_tool_renders_readable_location_and_bounded_content_once(tmp_path: Path) -> None:
    """Item #10: completed read tool shows readable location and globally bounded ACP content once."""
    async with make_agent_harness(tmp_path, name="item10") as h:
        await h.agent.handle_message(make_request(message="tool_read_content", workdir=h.workdir))
        rows = h.controller.events("toolcall")
        assert len(rows) == 1
        body = rows[0][1]
        assert "notes.txt:3" in body
        assert body.count("notes.txt:3") == 1
        assert "line 1 from notes" in body
        assert "line 4 from notes" in body
        assert "line 5 from notes" not in body


@pytest.mark.asyncio
async def test_rejected_followup_prompt_reclaims_original_running_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item #13: follow-up rejected before handoff cancels/terminates original prompt before settlement."""
    monkeypatch.setattr(agy_agent_module, "_STOP_CANCEL_GRACE_SECONDS", 0.2)
    started = asyncio.Event()

    async with make_agent_harness(tmp_path, record_rpc=True, name="item13") as h:
        h.controller.note_session_tokens = lambda *_a, **_kw: started.set()
        req = make_request(message="gate_ignore_cancel", workdir=h.workdir, platform_specific={"turn_token": "T"})
        target = ActiveSteerTarget(req.composite_session_id, "T", req.context, req, h.agent)
        task = h.start_turn(req)
        await asyncio.wait_for(started.wait(), timeout=5.0)
        session = h.agent._sessions[h.agent.runtime_turn_key(req)]
        proc = session.client._process
        assert proc is not None
        native = h.agent.steering_native_turn_id(target)
        assert native is not None
        receipt = await h.agent.steer_active_turn(
            SteerRequest("ses_1", "T", native, "reject_followup", attempt_id="B"),
            target,
        )
        await task

        assert receipt.outcome != SteerOutcome.ACCEPTED
        results = [(text, bool(kw.get("is_error"))) for kind, text, kw in h.controller.emitted if kind == "result"]
        assert len(results) == 1 and results[0][1] is True
        assert len(h.rpcs("session/cancel")) == 1
        # Peer ignored session/cancel, so Avibe terminated the subprocess before settlement.
        assert proc.returncode is not None


@pytest.mark.asyncio
async def test_permission_request_honors_shared_tool_policy_denial_without_title_inference(tmp_path: Path) -> None:
    """Item #14: identifiable denied tool is rejected (never approved or reject_always); title is never inferred."""
    async with make_agent_harness(tmp_path, name="item14") as h:
        session = SimpleNamespace(
            native_session_id="sess-1",
            retired=False,
            active_turn=SimpleNamespace(settled=False, cancelled=False),
        )
        options_with_reject = [
            {"optionId": "allow-1", "kind": "allow_once"},
            {"optionId": "reject-1", "kind": "reject_once"},
            {"optionId": "reject-all", "kind": "reject_always"},
        ]
        # Identifiable denied tool -> reject_once (not allow_once, not reject_always).
        denied = await h.agent._handle_server_request(
            session,  # type: ignore[arg-type]
            "session/request_permission",
            {
                "sessionId": "sess-1",
                "toolCall": {"toolCallId": "tc-1", "name": "CronCreate", "rawInput": {}},
                "options": options_with_reject,
            },
        )
        assert denied == {"outcome": {"outcome": "selected", "optionId": "reject-1"}}

        # Without reject_once, falls back to cancelled rather than persistent reject_always.
        denied_no_once = await h.agent._handle_server_request(
            session,  # type: ignore[arg-type]
            "session/request_permission",
            {
                "sessionId": "sess-1",
                "toolCall": {"toolCallId": "tc-2", "name": "CronCreate", "rawInput": {}},
                "options": [
                    {"optionId": "allow-1", "kind": "allow_once"},
                    {"optionId": "reject-all", "kind": "reject_always"},
                ],
            },
        )
        assert denied_no_once == {"outcome": {"outcome": "cancelled"}}

        # Allowed tool -> allow_once preserved.
        allowed = await h.agent._handle_server_request(
            session,  # type: ignore[arg-type]
            "session/request_permission",
            {
                "sessionId": "sess-1",
                "toolCall": {"toolCallId": "tc-3", "name": "ReadFile", "rawInput": {"path": "notes.txt"}},
                "options": options_with_reject,
            },
        )
        assert allowed == {"outcome": {"outcome": "selected", "optionId": "allow-1"}}

        # Display title alone is NOT treated as tool identity.
        title_only = await h.agent._handle_server_request(
            session,  # type: ignore[arg-type]
            "session/request_permission",
            {
                "sessionId": "sess-1",
                "toolCall": {"toolCallId": "tc-4", "title": "CronCreate"},
                "options": options_with_reject,
            },
        )
        assert title_only == {"outcome": {"outcome": "selected", "optionId": "allow-1"}}


@pytest.mark.parametrize(
    ("language", "sentence"),
    [("en", "Antigravity returned no selectable models. This turn did not start."),
     ("zh", "Antigravity 没有返回可选模型，这一轮没有开始。")],
)
def test_no_selectable_model_notice_is_localized_and_keeps_the_diagnostic(language: str, sentence: str) -> None:
    from modules.agents.antigravity.agent import AntigravityAgent
    from modules.agents.antigravity.models import AntigravityModelSelectionError

    err = AntigravityModelSelectionError(
        "Antigravity ACP server did not advertise a selectable 'model' config option for 'm'.",
        reason="model_option_unavailable",
    )
    diagnostic, display, reason = AntigravityAgent._classify_failure(err, language=language)
    assert display == f"❌ {sentence}" and "did not advertise" in diagnostic and reason == "model_option_unavailable"


def test_other_model_selection_failures_keep_the_generic_notice() -> None:
    from modules.agents.antigravity.agent import AntigravityAgent
    from modules.agents.antigravity.models import AntigravityModelSelectionError

    err = AntigravityModelSelectionError("Antigravity model 'm' is not supported.", reason="model_unsupported")
    _, display, _ = AntigravityAgent._classify_failure(err, language="en")
    assert "no selectable models" not in display and "not supported" in display
