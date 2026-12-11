"""Check Hub's route menu against the native launch consumers; no CLI processes."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.handlers.model_hub.member_declarations import record_listing
from modules.agents.model_hub import ModelHubRuntimeRouter, bind_launch, opencode_model_catalog_for_overlay
from tests.test_model_hub_member_dispatch import setup, listing
from vibe.api import _hub_route_menu


@pytest.mark.parametrize("backend", ["codex", "claude", "opencode"])
@pytest.mark.asyncio
async def test_native_member_effort_offered_is_sent(tmp_path, monkeypatch, backend):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    service, source = setup(tmp_path)
    config = service.store.load()
    agent = config.agents[backend]
    mid = "opaque-high"
    level = "xhigh"
    model = replace(
        config.agents["vibey"].models[-1],
        reasoning_efforts=["low", "medium", "high"],
        native_protocol="openai_responses" if backend == "opencode" else None,
    )
    agent.mode = "hub"
    agent.models = [model]
    agent.sources.order = [source.id]
    agent.routes = {}
    if backend == "opencode":
        agent.menu.checked = [mid]
    record_listing(source, listing())
    (row,) = _hub_route_menu(service.get_agent_sources(backend))
    assert row["value"] == mid
    router = ModelHubRuntimeRouter(service=service, overlay_path=tmp_path / "opencode.json")
    monkeypatch.setattr(router, "_gateway_credentials", AsyncMock(return_value=("http://127.0.0.1:9", "fixture")))
    route = service._invocation_resolution(config, backend, mid)
    launch = router._describe_launch(config, backend, mid, route)
    assert (launch.source_id, launch.target_model) == (source.id, mid)
    if backend == "codex":
        from tests.test_codex_agent import CodexAgent, init_generation_state

        adapter = init_generation_state(object.__new__(CodexAgent))
        adapter.controller = SimpleNamespace(model_hub_runtime=router)
        req = SimpleNamespace(
            context=SimpleNamespace(),
            subagent_name=None,
            subagent_model=None,
            vibe_agent_model=mid,
            vibe_agent_reasoning_effort=level,
        )
        bind_launch(req.context, launch)
        sent = adapter._resolve_codex_agent_settings(req)[2]
    elif backend == "claude":
        from tests.test_claude_cli_path import (
            _Controller,
            _StubClaudeAgentOptions,
            RoutingSettings,
            SessionHandler,
            MessageContext,
            session_handler_module,
        )

        captured = {}

        class Client:
            def __init__(self, options):
                captured["options"] = options

            async def connect(self):
                pass

        monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
        monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", Client)
        controller = _Controller(tmp_path)
        controller.model_hub_runtime = SimpleNamespace(
            resolve=AsyncMock(
                return_value=replace(launch, gateway_base_url="http://127.0.0.1:9", gateway_token="fixture")
            )
        )
        controller.settings_manager.get_channel_routing = lambda _: RoutingSettings(model=mid, reasoning_effort=level)
        await SessionHandler(controller).get_or_create_claude_session(MessageContext(user_id="U123", channel_id="C123"))
        from claude_agent_sdk import ClaudeAgentOptions
        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

        command = SubprocessCLITransport(
            prompt="fixture", options=ClaudeAgentOptions(**vars(captured["options"]))
        )._build_command()
        sent = command[command.index("--effort") + 1] if "--effort" in command else None
    else:
        from modules.agents.opencode.utils import resolve_opencode_reasoning_effort

        overlay = await router.prepare_opencode_overlay(config=config)
        provider = dict(overlay.model_provider_ids)[mid]
        sent = resolve_opencode_reasoning_effort(
            {"providerID": provider, "modelID": mid}, level, opencode_model_catalog_for_overlay(overlay)
        )
    if backend == "opencode":
        # Its private overlay still has only the saved variants. Do not offer an effort
        # the actual consumer drops, and keep the existing supported choice usable.
        assert (level in row["reasoning_efforts"], sent) == (False, None)
        assert "high" in row["reasoning_efforts"]
        assert resolve_opencode_reasoning_effort(
            {"providerID": provider, "modelID": mid}, "high", opencode_model_catalog_for_overlay(overlay)
        ) == "high"
    else:
        assert (level in row["reasoning_efforts"], sent) == (True, level)
    assert model.reasoning_efforts == ["low", "medium", "high"]
