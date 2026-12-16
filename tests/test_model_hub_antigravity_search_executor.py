"""An Antigravity hub subscription as a Google Search executor (``vibey-hosted-tools.md`` §6).

Antigravity refuses built-in Google Search next to function declarations, so a Gemini subscription's
models never declare native ``web_search`` on the agent hop. They keep the ordinary ``web_search``
function and the Source runs that search as a search-only Google Search request on its executor
model while the user's native-search preference is on; the saved executor order stays the fallback.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from config.v2_config import (
    KEYLESS_EXA_SOURCE_ID,
    ModelHubAgentSupplyConfig,
    ModelHubConfig,
    ModelHubHostedToolConfig,
    ModelHubModelConfig,
    ModelHubSourceConfig,
    ModelHubSourceStateConfig,
)
from core.handlers.model_hub.capability_evidence import CapabilityEvidenceStore
from core.handlers.model_hub.hosted_executor import ExecutorCall, executor_request
from core.handlers.model_hub.hosted_tools import (
    HostedEvidence,
    freeze_turn_tools,
    hop_hosted_tools,
    hosted_tool_facts,
    listed_executor_model,
)
from vibe.backend_model_catalog import executor_wire_protocol, hosted_tool_spec

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
ANTIGRAVITY = "src_antigravity1"
XAI = "src_xai00001"


def _source(source_id: str, *, kind: str, vendor: str, protocol: str, models: tuple[str, ...]) -> ModelHubSourceConfig:
    return ModelHubSourceConfig(
        id=source_id,
        kind=kind,
        vendor=vendor,
        display_name="Gemini" if vendor == "gemini" else "xAI",
        protocol=protocol,
        supply_channel="hub",
        billing="monthly" if kind == "subscription" else "metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id=model, provenance="discovered") for model in models],
        credential_ref=f"cred_{source_id}",
    )


def _antigravity() -> ModelHubSourceConfig:
    return _source(
        ANTIGRAVITY, kind="subscription", vendor="gemini", protocol="openai_chat",
        models=("gemini-4-neon-high", "gemini-3.5-flash-lite", "claude-opus-5-5-high"),
    )


def _xai() -> ModelHubSourceConfig:
    return _source(
        XAI, kind="api_key", vendor="xai", protocol="openai_responses",
        models=("grok-4.20-0309-non-reasoning",),
    )


def _config(*, prefer_native: bool = True) -> ModelHubConfig:
    sources = [_antigravity(), _xai()]
    vibey = ModelHubAgentSupplyConfig.default("vibey", mode="hub")
    vibey = replace(vibey, sources=replace(vibey.sources, order=[source.id for source in sources]))
    config = ModelHubConfig(
        sources=sources,
        hosted_tools={"web_search": ModelHubHostedToolConfig(
            enabled=True, executor_order=(XAI,), prefer_native=prefer_native,
        )},
    )
    config.agents["vibey"] = vibey
    return config


def _evidence(tmp_path) -> HostedEvidence:
    return HostedEvidence(CapabilityEvidenceStore(tmp_path / "evidence.json"), "model-hub-engine-v8.1.28-3", "avibe")


def test_a_gemini_subscription_model_keeps_the_function_and_runs_google_search_as_executor(tmp_path):
    source = _antigravity()
    facts = hosted_tool_facts(
        source, "gemini-4-neon-high", "web_search", evidence=_evidence(tmp_path), spec_for=hosted_tool_spec,
    )
    assert (facts.native, facts.replay) == ("unsupported", "unsupported")
    # The agent wire stays openai_chat; only the search-only executor call speaks google on an executor model.
    assert executor_wire_protocol(source.vendor, source.protocol, source.kind, "gemini-4-neon-high") == "openai_chat"
    assert listed_executor_model(source, "web_search", spec_for=hosted_tool_spec) == "gemini-3.5-flash-lite"
    request = executor_request(
        ExecutorCall("web_search", {"query": "今天的 BTC 价格"}), source, "gemini-3.5-flash-lite",
        {"type": "google_search"}, (),
    )
    assert request.protocol == "google"
    assert set(request) == {"systemInstruction", "contents", "tools", "generationConfig"}
    assert request["tools"] == [{"googleSearch": {}}]
    assert "with Google Search" in request["systemInstruction"]["parts"][0]["text"]
    assert request["contents"] == [{"role": "user", "parts": [{"text": "今天的 BTC 价格"}]}]


@pytest.mark.parametrize(
    "engine", ["model-hub-engine-v8.1.28-2", "unknown-engine"], ids=["engine-2", "unknown-engine"],
)
def test_before_engine_3_the_antigravity_source_is_not_offered_as_executor(tmp_path, engine):
    evidence = HostedEvidence(CapabilityEvidenceStore(tmp_path / "evidence.json"), engine, "avibe")
    turn = freeze_turn_tools(_config(), evidence=evidence, spec_for=hosted_tool_spec, primary_source_id=ANTIGRAVITY)
    slots = [slot for slot in turn.executors["web_search"] if slot.source_id != KEYLESS_EXA_SOURCE_ID]
    assert [(slot.source_id, slot.preferred) for slot in slots] == [(XAI, False)]


def test_prefer_native_tries_the_turns_own_google_search_executor_before_the_saved_order(tmp_path):
    evidence = _evidence(tmp_path)
    on = freeze_turn_tools(_config(), evidence=evidence, spec_for=hosted_tool_spec, primary_source_id=ANTIGRAVITY)
    on_slots = [slot for slot in on.executors["web_search"] if slot.source_id != KEYLESS_EXA_SOURCE_ID]
    assert [(slot.source_id, slot.model_id, slot.preferred) for slot in on_slots] == [
        (ANTIGRAVITY, "gemini-3.5-flash-lite", True),
        (XAI, "grok-4.20-0309-non-reasoning", False),
    ]
    off = freeze_turn_tools(
        _config(prefer_native=False), evidence=evidence, spec_for=hosted_tool_spec, primary_source_id=ANTIGRAVITY,
    )
    off_slots = [slot for slot in off.executors["web_search"] if slot.source_id != KEYLESS_EXA_SOURCE_ID]
    assert [(slot.source_id, slot.preferred) for slot in off_slots] == [(XAI, False), (ANTIGRAVITY, False)]


def test_a_source_filtered_turn_keeps_only_the_function_and_its_saved_order(tmp_path):
    evidence = _evidence(tmp_path)
    config = _config()
    turn = freeze_turn_tools(
        config, evidence=evidence, spec_for=hosted_tool_spec, source_filter=True, primary_source_id=ANTIGRAVITY,
    )
    assert turn.prefer_native is False
    slots = [slot for slot in turn.executors["web_search"] if slot.source_id != KEYLESS_EXA_SOURCE_ID]
    assert [(slot.source_id, slot.preferred) for slot in slots] == [(XAI, False), (ANTIGRAVITY, False)]
    assert hop_hosted_tools(
        turn, _antigravity(), "gemini-4-neon-high", evidence=evidence, spec_for=hosted_tool_spec,
    )["web_search"] == {"native": "unsupported", "replay": "unsupported"}
