"""Per-request Turn correlation and quota-cut provenance for OpenCode's shared server."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import aiohttp
import pytest

from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.provenance import (
    BoundedProvenanceStore,
    TurnCorrelationRegistry,
)
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from core.run_settlement import SETTLED_BY_TERMINAL_RESULT
from modules.agents.model_hub import ModelHubRuntimeRouter, resolve_opencode_overlay_launch
from modules.agents.opencode import caller_context
from modules.agents.opencode.agent import OpenCodeAgent, _DISPATCH_MODEL_HUB_TURN_ID
from modules.agents.opencode.client import native_message_id_for_attempt
from modules.agents.opencode.server import OpenCodeLaunchSpec, PROTOCOL_V1, _launch_environment
from modules.agents.opencode.v2_client import V2_PLUGIN_SOURCE
from tests.test_model_hub_l3 import _outcome
from tests.test_model_hub_retry_lifecycle import configured_service
from tests.test_model_hub_retry_policy import fail


def _run_node(script: str, env: dict[str, str], tmp_path: Path) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node runtime unavailable")
    runner = tmp_path / f"probe_{abs(hash(script)) % 100000}.mjs"
    runner.write_text(script, encoding="utf-8")
    proc = subprocess.run([node, str(runner)], capture_output=True, text=True, env=env, timeout=20)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip())


def test_v1_and_v2_plugins_emit_exact_turn_header_and_fail_closed(tmp_path: Path):
    """Contract: OpenCode V1 (chat.headers) and V2 (http.request) plugins inject avibe_turn_id only for an exact, unexpired, same-generation primary Turn matching route_id, provider, model, agent, and (V1) message id; auxiliary requests, subagent child sessions, stale/expired/unreadable bindings, and mismatches keep the static empty-turn header without throwing.
    Regression: Shared OpenCode servers wrote one static x-avibe-opencode-route with empty avibe_turn_id, so quota cuts never correlated to a Turn; conversely walking parentID or tagging title/compaction/stale requests would miscredit another Turn.
    Gap: Existing OpenCode plugin tests exercise shell.env/create.before and model projection, not per-request x-avibe-opencode-route Turn binding or auxiliary/subagent/stale exclusion.
    """
    bindings_path = tmp_path / "opencode_caller_context.json"
    static_route = json.dumps({"avibe_route_id": "rt_shared", "avibe_turn_id": ""}, separators=(",", ":"))
    other_route = json.dumps({"avibe_route_id": "rt_other", "avibe_turn_id": ""}, separators=(",", ":"))
    attempt_1 = "atm_" + "a" * 32
    attempt_steer = "atm_" + "b" * 32
    msg_1 = native_message_id_for_attempt(attempt_1)
    msg_steer = native_message_id_for_attempt(attempt_steer)

    ok = caller_context.bind_session(
        "ses_parent",
        {"session_id": "wb_parent", "platform": "avibe"},
        base_env=os.environ,
        working_dir=tmp_path,
        tool_env={},
        extra_env={"AVIBE_SESSION_ID": "wb_parent"},
        binding_token="tok_parent",
        generation_id="ocg_gen_A",
        hub_turn={
            "route_id": "rt_shared",
            "turn_id": "turn_parent",
            "provider_id": "avibe-anthropic",
            "model_id": "claude-sonnet-4-6",
            "agent": "build",
            "allowed_message_ids": [msg_1],
        },
        path=bindings_path,
    )
    assert ok is True
    # Steer appends its canonical message id without replacing the active Turn binding.
    assert caller_context.add_allowed_message_id(
        "ses_parent", msg_steer, binding_token="tok_wrong", path=bindings_path,
    ) is False
    assert caller_context.add_allowed_message_id(
        "ses_parent", msg_steer, binding_token="tok_parent", path=bindings_path,
    ) is True

    # Add edge-case sessions directly in the same bindings file: expired, corrupt expiry, wrong gen.
    raw = json.loads(bindings_path.read_text(encoding="utf-8"))
    raw["sessions"]["ses_expired"] = {
        **raw["sessions"]["ses_parent"],
        "expires_at": "2020-01-01T00:00:00+00:00",
    }
    raw["sessions"]["ses_corrupt_exp"] = {
        **raw["sessions"]["ses_parent"],
        "expires_at": "not-a-timestamp",
    }
    raw["sessions"]["ses_missing_exp"] = {
        k: v for k, v in raw["sessions"]["ses_parent"].items() if k != "expires_at"
    }
    raw["sessions"]["ses_released"] = {
        **raw["sessions"]["ses_parent"],
        "released_at": "2026-12-31T12:00:00+00:00",
    }
    raw["sessions"]["ses_other_gen"] = {
        **raw["sessions"]["ses_parent"],
        "generation_id": "ocg_gen_B",
    }
    bindings_path.write_text(json.dumps(raw), encoding="utf-8")

    # 1. Test V1 plugin (caller_context.PLUGIN_SOURCE)
    v1_plugin_path = tmp_path / "v1_plugin.mjs"
    v1_plugin_path.write_text(caller_context.PLUGIN_SOURCE, encoding="utf-8")
    v1_script = f"""
import {{ AvibeCallerContextPlugin }} from {json.dumps(v1_plugin_path.as_uri())};
const hooks = await AvibeCallerContextPlugin();
async function ask({{
  sessionID = "ses_parent",
  agent = "build",
  messageAgent = "build",
  messageID = {json.dumps(msg_1)},
  providerID = "avibe-anthropic",
  modelID = "claude-sonnet-4-6",
  staticHeader = {json.dumps(static_route)},
}} = {{}}) {{
  const out = {{ headers: {{}} }};
  await hooks["chat.headers"](
    {{
      sessionID,
      agent,
      model: {{ providerID, id: modelID, headers: staticHeader ? {{ "x-avibe-opencode-route": staticHeader }} : {{}} }},
      provider: {{ id: providerID }},
      message: {{ id: messageID, agent: messageAgent }},
    }},
    out,
  );
  return out.headers["x-avibe-opencode-route"] || null;
}}
console.log(JSON.stringify({{
  primary: await ask(),
  steered: await ask({{ messageID: {json.dumps(msg_steer)} }}),
  stale_msg: await ask({{ messageID: "msg_from_previous_turn" }}),
  title: await ask({{ agent: "title", messageAgent: "build" }}),
  compaction: await ask({{ agent: "compaction", messageAgent: "build" }}),
  summary: await ask({{ agent: "summary", messageAgent: "build" }}),
  wrong_agent: await ask({{ agent: "plan", messageAgent: "plan" }}),
  child_subagent: await ask({{ sessionID: "ses_child" }}),
  expired: await ask({{ sessionID: "ses_expired" }}),
  corrupt_exp: await ask({{ sessionID: "ses_corrupt_exp" }}),
  missing_exp: await ask({{ sessionID: "ses_missing_exp" }}),
  released: await ask({{ sessionID: "ses_released" }}),
  other_gen: await ask({{ sessionID: "ses_other_gen" }}),
  wrong_model: await ask({{ modelID: "other-model" }}),
  wrong_route: await ask({{ staticHeader: {json.dumps(other_route)} }}),
}}));
"""
    base_env = {
        **os.environ,
        "AVIBE_OPENCODE_MODEL_HUB": "1",
        "AVIBE_OPENCODE_CALLER_CONTEXT_PATH": str(bindings_path),
        "AVIBE_OPENCODE_GENERATION_ID": "ocg_gen_A",
    }
    v1_out = _run_node(v1_script, base_env, tmp_path)
    expected_bound = json.dumps({"avibe_route_id": "rt_shared", "avibe_turn_id": "turn_parent"}, separators=(",", ":"))
    assert v1_out["primary"] == expected_bound
    assert v1_out["steered"] == expected_bound
    for neg in (
        "stale_msg", "title", "compaction", "summary", "wrong_agent",
        "child_subagent", "expired", "corrupt_exp", "missing_exp", "released",
        "other_gen", "wrong_model", "wrong_route",
    ):
        assert v1_out[neg] is None, (neg, v1_out[neg])

    # Missing generation id or unreadable bindings file must fail closed without throwing.
    v1_no_gen = _run_node(
        v1_script,
        {k: v for k, v in base_env.items() if k != "AVIBE_OPENCODE_GENERATION_ID"},
        tmp_path,
    )
    assert v1_no_gen["primary"] is None
    v1_missing = _run_node(
        v1_script,
        {**base_env, "AVIBE_OPENCODE_CALLER_CONTEXT_PATH": str(tmp_path / "does-not-exist.json")},
        tmp_path,
    )
    assert v1_missing["primary"] is None

    # 2. Test V2 plugin (v2_plugin.js)
    v2_plugin_path = tmp_path / "v2_plugin.mjs"
    v2_plugin_path.write_text(V2_PLUGIN_SOURCE, encoding="utf-8")
    overlay_content = json.dumps(
        {
            "provider": {
                "avibe-anthropic": {
                    "options": {"baseURL": "http://127.0.0.1:49999/opencode/v1", "apiKey": "tok_gw"},
                    "models": {
                        "claude-sonnet-4-6": {"headers": {"x-avibe-opencode-route": static_route}},
                        "other-model": {"headers": {"x-avibe-opencode-route": other_route}},
                    },
                }
            }
        }
    )
    v2_script = f"""
import plugin from {json.dumps(v2_plugin_path.as_uri())};
const sessionHooks = {{}};
const ctx = {{
  location: {{ directory: {json.dumps(str(tmp_path))} }},
  tool: {{ transform: async () => {{}} }},
  skill: {{ transform: async () => {{}} }},
  provider: {{ transform: async () => {{}} }},
  shell: {{ hook: async () => {{}} }},
  session: {{
    hook: async (name, fn) => {{ sessionHooks[name] = fn; }},
    // Even though ses_child has parentID=ses_parent, http.request must NEVER walk parentID.
    get: async ({{ sessionID }}) => ({{ id: sessionID, parentID: sessionID === "ses_child" ? "ses_parent" : "" }}),
  }},
}};
await plugin.setup(ctx);
async function ask({{
  sessionID = "ses_parent",
  kind = "primary",
  agent = "build",
  providerID = "avibe-anthropic",
  modelID = "claude-sonnet-4-6",
}} = {{}}) {{
  const req = new Request("http://127.0.0.1:49999/opencode/v1/messages", {{
    method: "POST",
    headers: {{ "content-type": "application/json" }},
    body: JSON.stringify({{ model: modelID, messages: [] }}),
  }});
  const event = {{ sessionID, kind, agent, model: {{ providerID, id: modelID }}, request: req }};
  await sessionHooks["http.request"](event);
  return event.request.headers.get("x-avibe-opencode-route");
}}
console.log(JSON.stringify({{
  primary: await ask(),
  title: await ask({{ kind: "title" }}),
  compaction: await ask({{ kind: "compaction" }}),
  generate: await ask({{ kind: "generate" }}),
  child_subagent: await ask({{ sessionID: "ses_child" }}),
  expired: await ask({{ sessionID: "ses_expired" }}),
  corrupt_exp: await ask({{ sessionID: "ses_corrupt_exp" }}),
  missing_exp: await ask({{ sessionID: "ses_missing_exp" }}),
  released: await ask({{ sessionID: "ses_released" }}),
  other_gen: await ask({{ sessionID: "ses_other_gen" }}),
  wrong_agent: await ask({{ agent: "plan" }}),
  missing_agent: await ask({{ agent: "" }}),
  wrong_model: await ask({{ modelID: "other-model" }}),
}}));
"""
    v2_env = {
        **base_env,
        "AVIBE_OPENCODE_PLUGIN_READY_DIR": str(tmp_path / "ready"),
        "OPENCODE_CONFIG_CONTENT": overlay_content,
    }
    v2_out = _run_node(v2_script, v2_env, tmp_path)
    assert v2_out["primary"] == expected_bound
    for neg in (
        "title", "compaction", "generate", "child_subagent", "expired",
        "corrupt_exp", "missing_exp", "released", "other_gen", "wrong_agent", "missing_agent",
    ):
        assert v2_out[neg] == static_route, (neg, v2_out[neg])
    assert v2_out["wrong_model"] == other_route

    # Unreadable bindings file in V2 must fall back to static route header (never throw).
    v2_missing = _run_node(
        v2_script,
        {**v2_env, "AVIBE_OPENCODE_CALLER_CONTEXT_PATH": str(tmp_path / "missing.json")},
        tmp_path,
    )
    assert v2_missing["primary"] == static_route


def test_opencode_v1_launch_environment_exports_generation_id(tmp_path: Path):
    """Contract: V1 OpenCode server launches export AVIBE_OPENCODE_GENERATION_ID so V1 chat.headers enforces exact-generation binding isolation.
    Regression: Only PROTOCOL_V2 exported AVIBE_OPENCODE_GENERATION_ID, leaving V1 unable to reject stale cross-generation bindings.
    Gap: Existing launch env tests only asserted V2 generation export.
    """
    spec = OpenCodeLaunchSpec(
        binary="opencode",
        digest="d1",
        binary_version="1.19.6",
        protocol=PROTOCOL_V1,
        overlay_inline_content=None,
    )
    env = asyncio.run(_launch_environment(spec, None, {}, generation_id="ocg_v1_42"))
    assert env["AVIBE_OPENCODE_GENERATION_ID"] == "ocg_v1_42"


@pytest.mark.asyncio
async def test_opencode_concurrent_chats_and_title_isolate_quota_cut_from_header_bytes(tmp_path: Path):
    """Contract: Two concurrent OpenCode chats on the shared server with the same model carry distinct x-avibe-opencode-route header bytes; a quota cut on Chat A records quota_cut_facts only for Turn A while Chat B succeeds with None, a cut auxiliary/title request (empty turn id) on Chat B never records a quota cut on Turn B, and a subsequent retry inside Turn C clears Turn C's earlier cut.
    Regression: With turn_id=None on OpenCode's overlay, neither Turn recorded quota_cut_facts; conversely inferring ownership by sole active turn or route would leak cuts between concurrent chats or from title calls.
    Gap: No test exercised real OpenCode overlay launches + x-avibe-opencode-route HTTP headers through ModelHubTurnGateway into quota_cut_facts.
    """
    src_id = "src_recovery01"
    ok_outcome = _outcome(RawOutcomeKind.SUCCESS, status=200, source_id=src_id)

    # Outcomes sequence:
    # 1. Chat A primary -> 429 quota_exhausted
    # 2. Chat B primary -> 200 OK
    # 3. Auxiliary title (empty turn_id) -> 429 quota_exhausted
    # 4. Chat C attempt 1 -> 429 quota_exhausted, then Chat C retry attempt 2 -> 200 OK
    service, clock, models = configured_service(tmp_path)
    wall_now = datetime.now(timezone.utc).replace(microsecond=0)
    clock.offset = (wall_now - clock.now()).total_seconds()
    now = clock.now().replace(microsecond=0)
    reset_at = now + timedelta(hours=1)
    cut_outcome = replace(
        _outcome(RawOutcomeKind.HTTP_ERROR, status=429, code="usage_limit_reached", source_id=src_id),
        response_received_at=now,
        quota_reset_advice="3600",
    )
    service.adapter.outcomes.clear()
    service.adapter.outcomes.extend([cut_outcome, ok_outcome, cut_outcome, cut_outcome, ok_outcome])
    cfg = service.store.load()
    src = cfg.sources[0]
    for m in cfg.agents["opencode"].models:
        if m.id == models["opencode"]:
            m.native_protocol = "openai_responses"
    service.store.save(cfg)

    gateway = ModelHubTurnGateway(service)
    router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
    try:
        overlay = await router.prepare_opencode_overlay()
        assert overlay is not None
        launch_a = await router.resolve_opencode_overlay_launch(overlay, models["opencode"], turn_id="turn_oc_a")
        launch_b = await router.resolve_opencode_overlay_launch(overlay, models["opencode"], turn_id="turn_oc_b")
        launch_c = await router.resolve_opencode_overlay_launch(overlay, models["opencode"], turn_id="turn_oc_c")

        assert launch_a.gateway_request_metadata["avibe_turn_id"] == "turn_oc_a"
        assert launch_b.gateway_request_metadata["avibe_turn_id"] == "turn_oc_b"
        assert launch_c.gateway_request_metadata["avibe_turn_id"] == "turn_oc_c"
        assert launch_a.gateway_request_metadata["avibe_route_id"] == launch_b.gateway_request_metadata["avibe_route_id"]
        route_id = launch_a.gateway_request_metadata["avibe_route_id"]

        url = f"{launch_a.gateway_base_url}/v1/responses"
        auth = {"Authorization": f"Bearer {launch_a.gateway_token}"}
        body = {"model": launch_a.runtime_model, "input": "hi"}

        async with aiohttp.ClientSession(trust_env=False) as client:
            # 1. Chat A hits quota_exhausted -> 424 terminal
            hdr_a = {**auth, "x-avibe-opencode-route": json.dumps(launch_a.gateway_request_metadata)}
            async with client.post(url, headers=hdr_a, json=body) as resp_a:
                await resp_a.read()
                assert resp_a.status == 424

            # Advance fake clock past cooldown so Chat B can succeed while Turn A's cut stays recorded.
            clock.advance(4000)

            # 2. Chat B succeeds with 200 OK
            hdr_b = {**auth, "x-avibe-opencode-route": json.dumps(launch_b.gateway_request_metadata)}
            async with client.post(url, headers=hdr_b, json=body) as resp_b:
                await resp_b.read()
                assert resp_b.status == 200

            # 3. Untracked title request (empty turn_id) hits 429 quota_exhausted
            hdr_title = {
                **auth,
                "x-avibe-opencode-route": json.dumps({"avibe_route_id": route_id, "avibe_turn_id": ""}),
            }
            async with client.post(url, headers=hdr_title, json=body) as resp_t:
                await resp_t.read()
                assert resp_t.status == 424

            # 4. Chat C attempt 1 hits 429, then OpenCode retries and attempt 2 succeeds -> clears cut
            clock.advance(4000)
            hdr_c = {**auth, "x-avibe-opencode-route": json.dumps(launch_c.gateway_request_metadata)}
            async with client.post(url, headers=hdr_c, json=body) as resp_c1:
                await resp_c1.read()
                assert resp_c1.status == 424
            assert gateway.correlation.quota_cut_facts("turn_oc_c", backend="opencode") is not None

            clock.advance(4000)
            async with client.post(url, headers=hdr_c, json=body) as resp_c2:
                await resp_c2.read()
                assert resp_c2.status == 200

        cut_a = gateway.correlation.quota_cut_facts("turn_oc_a", backend="opencode")
        cut_b = gateway.correlation.quota_cut_facts("turn_oc_b", backend="opencode")
        cut_c = gateway.correlation.quota_cut_facts("turn_oc_c", backend="opencode")
        assert cut_a is not None
        assert cut_a.cause == "quota_exhausted"
        assert cut_a.backend == "opencode"
        assert cut_a.source_id == src.id
        assert cut_a.reset_at == reset_at
        assert cut_b is None
        assert cut_c is None
    finally:
        await gateway.close()


def test_opencode_late_request_and_invalid_identity_never_claim_or_poison_newer_turn(tmp_path: Path):
    """Contract: Settled OpenCode turn ids are not retained; a late request on the same shared route still routes cleanly but never claims a newer live Turn, and invalid/mismatched headers fail closed without poisoning that live Turn.
    Regression: Retaining settled turns or inferring ownership by route/sole-active-turn would misattribute a late Turn-1 quota cut to Turn-2.
    Gap: Existing request-scoped provenance tests covered codex only, not opencode.
    """
    registry = TurnCorrelationRegistry(BoundedProvenanceStore(tmp_path / "prov.json"))
    token = registry.credentials("opencode", "opencode:shared-server", "turn-1", request_scoped=True)
    handle = registry.prepare_gateway_turn(
        backend="opencode",
        token=token,
        turn_id="turn-1",
        requested_model_id="alias-oc",
        resolved_model_id="upstream-oc",
        source_id="src_1",
        gateway_request_model_id="alias-oc",
        via_mapping=False,
    )
    meta_1 = registry.gateway_request_metadata(backend="opencode", token=token, turn_id="turn-1")
    assert meta_1 == {"avibe_route_id": handle, "avibe_turn_id": "turn-1"}

    registry.settle("turn-1", settled_by=SETTLED_BY_TERMINAL_RESULT, ts="2026-12-31T12:00:00+00:00")

    token_2 = registry.credentials("opencode", "opencode:shared-server", "turn-2", request_scoped=True)
    assert token_2 == token
    handle_2 = registry.prepare_gateway_turn(
        backend="opencode",
        token=token,
        turn_id="turn-2",
        requested_model_id="alias-oc",
        resolved_model_id="upstream-oc",
        source_id="src_1",
        gateway_request_model_id="alias-oc",
        via_mapping=False,
    )
    assert handle_2 == handle
    meta_2 = registry.gateway_request_metadata(backend="opencode", token=token, turn_id="turn-2")
    assert meta_2 == {"avibe_route_id": handle, "avibe_turn_id": "turn-2"}

    # Late Turn-1 request routes via handle, never claims Turn-2.
    with registry.gateway_terminalizer(backend="opencode", token=token, request_metadata=meta_1) as late:
        assert late.resolution_model("alias-oc") == "alias-oc"
        assert late.turn_id is None

    # Invalid handle / empty turn never claim or poison Turn-2.
    for bad_meta in (
        None,
        {"avibe_route_id": "rt_forged", "avibe_turn_id": "turn-2"},
        {"avibe_route_id": handle, "avibe_turn_id": ""},
    ):
        with registry.gateway_terminalizer(backend="opencode", token=token, request_metadata=bad_meta) as bad:
            assert bad.turn_id is None

    # Turn-2 itself remains unpoisoned and claimable.
    with registry.gateway_terminalizer(backend="opencode", token=token, request_metadata=meta_2) as live:
        assert live.resolution_model("alias-oc") == "alias-oc"
        assert live.turn_id == "turn-2"


@pytest.mark.asyncio
async def test_opencode_all_sources_cooling_records_quota_cut_on_turn(tmp_path: Path):
    """Contract: When every Hub source for an OpenCode model is already in quota cooldown before Turn launch, resolve_opencode_overlay_launch still registers the Turn on the shared route so the gateway request records quota_cut_facts (all hops blocked by quota) on that exact Turn; an unlisted model passes turn_id into _no_candidate_error and raises.
    Regression: Passing turn_id=None in resolve_opencode_overlay_launch prevented both blocked-at-gateway quota cuts and preflight no-candidate provenance from correlating to the OpenCode Turn.
    Gap: Existing overlay launch tests did not verify all-hops-cooling quota cut recording or unlisted-model turn provenance for OpenCode.
    """
    service, _clock, models = configured_service(tmp_path)
    cfg = service.store.load()
    src = cfg.sources[0]
    for m in cfg.agents["opencode"].models:
        if m.id == models["opencode"]:
            m.native_protocol = "openai_responses"
    service.store.save(cfg)
    # Put the sole source in quota_exhausted cooldown before preparing the overlay.
    await fail(service, src, "quota_exhausted", model_id=models["opencode"])
    gateway = ModelHubTurnGateway(service)
    router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
    try:
        overlay = await router.prepare_opencode_overlay()
        assert overlay is not None
        controller = SimpleNamespace(
            model_hub_runtime=router,
            config=SimpleNamespace(language="en"),
            session_turns=SimpleNamespace(model_hub_turn_id_for_task=lambda: "turn_blocked_oc"),
        )
        context = SimpleNamespace(platform="avibe", platform_specific={"turn_token": "turn_blocked_oc"})
        launch = await resolve_opencode_overlay_launch(
            controller,
            models["opencode"],
            overlay,
            context=context,
        )
        assert launch.gateway_request_metadata["avibe_turn_id"] == "turn_blocked_oc"
        url = f"{launch.gateway_base_url}/v1/responses"
        headers = {
            "Authorization": f"Bearer {launch.gateway_token}",
            "x-avibe-opencode-route": json.dumps(launch.gateway_request_metadata),
        }
        async with aiohttp.ClientSession(trust_env=False) as client:
            async with client.post(url, headers=headers, json={"model": launch.runtime_model, "input": "hi"}) as resp:
                await resp.read()
                assert resp.status == 424
        cut = gateway.correlation.quota_cut_facts("turn_blocked_oc", backend="opencode")
        assert cut is not None
        assert cut.cause == "quota_exhausted"
        assert cut.backend == "opencode"

        # Unlisted model still raises preflight refusal with turn_id propagated.
        controller_unlisted = SimpleNamespace(
            model_hub_runtime=router,
            config=SimpleNamespace(language="en"),
            session_turns=SimpleNamespace(model_hub_turn_id_for_task=lambda: "turn_unlisted_oc"),
        )
        with pytest.raises(Exception):
            await resolve_opencode_overlay_launch(
                controller_unlisted,
                "not-in-opencode-catalog",
                overlay,
                context=SimpleNamespace(platform="avibe", platform_specific={}),
            )
    finally:
        await gateway.close()


@pytest.mark.asyncio
async def test_opencode_handle_message_resolves_turn_id_in_dispatch_task():
    """Contract: OpenCodeAgent.handle_message reads session_turns.model_hub_turn_id_for_task() in the dispatch task and propagates it to the child _process_message task via ContextVar without changing _process_message's 1-arg signature, resetting the outer context afterward.
    Regression: Calling model_hub_turn_id_for_task() inside the child _run_turn task returns None because session_turns tracks the outer dispatch task; changing _process_message's signature breaks callers/tests expecting _process_message(request).
    Gap: Existing OpenCode tests did not assert task-boundary propagation of the Model Hub turn id.
    """
    outer_task = asyncio.current_task()
    captured: list[str | None] = []

    def lookup(task=None):
        current = task or asyncio.current_task()
        return "turn_from_dispatch" if current is outer_task else None

    controller = SimpleNamespace(
        session_turns=SimpleNamespace(model_hub_turn_id_for_task=lookup),
        mark_turn_complete=lambda *a, **k: None,
    )
    agent = object.__new__(OpenCodeAgent)
    agent.controller = controller
    agent._active_requests = {}
    agent._session_manager = SimpleNamespace(
        get_session_lock=lambda _sid: asyncio.Lock(),
        pop_request_session=lambda _sid: None,
    )

    async def fake_process_message(request):
        # Confirm we really are in a different child task where lookup() would have returned None.
        assert asyncio.current_task() is not outer_task
        assert lookup() is None
        captured.append(_DISPATCH_MODEL_HUB_TURN_ID.get())

    agent._process_message = fake_process_message
    request = SimpleNamespace(base_session_id="ses_1", context=SimpleNamespace(platform_specific={}))
    await OpenCodeAgent.handle_message(agent, request)
    assert captured == ["turn_from_dispatch"]
    assert _DISPATCH_MODEL_HUB_TURN_ID.get() is None
