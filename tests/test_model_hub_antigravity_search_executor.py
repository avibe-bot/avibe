"""An Antigravity hub subscription as a Google Search executor (``vibey-hosted-tools.md`` §6).

Antigravity refuses built-in Google Search next to function declarations, so a Gemini subscription's
models never declare native ``web_search`` on the agent hop. They keep the ordinary ``web_search``
function and the Source runs that search as a search-only Google Search request on its executor
model while the user's native-search preference is on; the saved executor order stays the fallback.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from datetime import datetime, timezone

import pytest

from config.v2_config import (
    KEYLESS_EXA_SOURCE_ID,
    ModelHubAgentSupplyConfig,
    ModelHubConfig,
    ModelHubExecutorSettings,
    ModelHubHostedToolConfig,
    ModelHubModelConfig,
    ModelHubSourceConfig,
    ModelHubSourceStateConfig,
)
from core.handlers.model_hub import search_chain as search_chain_module
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.capability_evidence import CapabilityEvidenceStore
from core.handlers.model_hub.hosted_executor import ExecutorCall, executor_request
from core.handlers.model_hub.hosted_tools import (
    HostedEvidence,
    freeze_turn_tools,
    hop_hosted_tools,
    hosted_tool_facts,
    hosted_tools_status,
    listed_executor_model,
)
from vibe.backend_model_catalog import hosted_tool_spec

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
        ANTIGRAVITY, kind="subscription", vendor="gemini", protocol="google",
        models=("gemini-4-neon-high", "gemini-3.5-flash-lite", "claude-opus-5-5-high"),
    )


def _xai() -> ModelHubSourceConfig:
    return _source(
        XAI, kind="api_key", vendor="xai", protocol="openai_responses",
        models=("grok-4.20-0309-non-reasoning",),
    )


def _config_with(sources: list[ModelHubSourceConfig], *, prefer_native: bool = True) -> ModelHubConfig:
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


def _config(*, prefer_native: bool = True) -> ModelHubConfig:
    return _config_with([_antigravity(), _xai()], prefer_native=prefer_native)


def _evidence(tmp_path) -> HostedEvidence:
    return HostedEvidence(CapabilityEvidenceStore(tmp_path / "evidence.json"), "model-hub-engine-v8.1.28-3", "avibe")


def test_a_gemini_subscription_model_keeps_the_function_and_runs_google_search_as_executor(tmp_path):
    source = _antigravity()
    facts = hosted_tool_facts(
        source, "gemini-4-neon-high", "web_search", evidence=_evidence(tmp_path), spec_for=hosted_tool_spec,
    )
    assert (facts.native, facts.replay) == ("unsupported", "unsupported")
    # Both use Google, but only a search-only executor may declare Google Search.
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


@pytest.mark.parametrize("model_id", ["gemini-4-flash-lite", "gemini-5-flash-lite", "gemini-10-flash-lite"])
def test_antigravity_only_uses_the_discovered_search_model(tmp_path, model_id):
    """MH-HOSTED-001: the next search-only ID must win without switching the agent to Google's wire."""
    source = _source(ANTIGRAVITY, kind="subscription", vendor="gemini", protocol="google",
                     models=("gemini-5-nova", "gemini-11-flash-lite-image", model_id))
    turn = freeze_turn_tools(_config_with([source]), evidence=_evidence(tmp_path), spec_for=hosted_tool_spec,
                             primary_source_id=source.id, primary_model_id="gemini-5-nova")
    slot = turn.executors["web_search"][0]
    assert (slot.source_id, slot.model_id, slot.preferred) == (ANTIGRAVITY, model_id, True)
    source.models[-1].retired = True
    assert listed_executor_model(source, "web_search", spec_for=hosted_tool_spec) is None


def test_hosted_executor_antigravity_web_search_request_matches_engine_baseline():
    """The exact payload hosted_executor builds for web_search must match the baseline the engine
    conversion test reads; changing the executor shape turns this red instead of silently skipping conversion."""

    baseline = json.loads(
        (Path(__file__).parent / "fixtures" / "antigravity_hosted_executor_search_request.json").read_text(encoding="utf-8")
    )
    query = baseline["contents"][0]["parts"][0]["text"]
    request = executor_request(
        ExecutorCall("web_search", {"query": query}), _antigravity(), "gemini-3.5-flash-lite", {"type": "google_search"}, (),
    )

    assert request.protocol == "google"
    assert dict(request) == baseline


@pytest.mark.parametrize(
    "engine", ["model-hub-engine-v8.1.28-2", "unknown-engine"], ids=["engine-2", "unknown-engine"],
)
def test_before_engine_3_the_antigravity_source_is_not_offered_as_executor(tmp_path, engine):
    evidence = HostedEvidence(CapabilityEvidenceStore(tmp_path / "evidence.json"), engine, "avibe")
    turn = freeze_turn_tools(_config(), evidence=evidence, spec_for=hosted_tool_spec, primary_source_id=ANTIGRAVITY, primary_model_id="gemini-4-neon-high")
    slots = [slot for slot in turn.executors["web_search"] if slot.source_id != KEYLESS_EXA_SOURCE_ID]
    assert [(slot.source_id, slot.preferred) for slot in slots] == [(XAI, False)]


def test_antigravity_claude_model_keeps_its_protocol_and_gets_the_same_own_search(tmp_path):
    evidence = _evidence(tmp_path)
    source = _antigravity()
    facts = hosted_tool_facts(
        source, "claude-opus-5-5-high", "web_search", evidence=evidence, spec_for=hosted_tool_spec,
    )
    assert (facts.native, facts.replay) == ("unsupported", "unsupported")
    turn = freeze_turn_tools(
        _config(), evidence=evidence, spec_for=hosted_tool_spec,
        primary_source_id=ANTIGRAVITY, primary_model_id="claude-opus-5-5-high",
    )
    slots = [slot for slot in turn.executors["web_search"] if slot.source_id != KEYLESS_EXA_SOURCE_ID]
    assert (slots[0].source_id, slots[0].model_id, slots[0].preferred) == (
        ANTIGRAVITY, "gemini-3.5-flash-lite", True,
    )


@pytest.mark.parametrize(
    ("source", "model_id", "declaration"),
    [
        (_source("src_anth00001", kind="subscription", vendor="anthropic", protocol="anthropic",
                 models=("claude-opus-5-5", "claude-haiku-4-5")), "claude-opus-5-5",
         {"type": "web_search_20250305", "name": "web_search", "max_uses": 5}),
        (_source("src_gemkey0001", kind="api_key", vendor="gemini", protocol="google",
                 models=("gemini-4-neon-high", "gemini-3.5-flash-lite")), "gemini-4-neon-high", {"type": "google_search"}),
        (_source("src_custom001", kind="api_key", vendor="custom", protocol="google",
                 models=("gemini-4-neon-high", "gemini-3.5-flash-lite")), "gemini-4-neon-high", {"type": "google_search"}),
    ],
    ids=["anthropic-subscription", "gemini-api-key", "custom-google-relay"],
)
def test_other_native_search_hops_keep_the_saved_executor_order(tmp_path, source, model_id, declaration):
    """MH-HOSTED-001: native search goes on the agent request, not a preferred proxy slot."""
    evidence = _evidence(tmp_path)
    turn = freeze_turn_tools(_config_with([source, _xai()]), evidence=evidence, spec_for=hosted_tool_spec,
                             primary_source_id=source.id, primary_model_id=model_id)
    search = hop_hosted_tools(turn, source, model_id, evidence=evidence, spec_for=hosted_tool_spec)["web_search"]
    assert search["native"] == "assumed"
    assert search["declaration"] == declaration
    slots = [slot for slot in turn.executors["web_search"] if slot.source_id != KEYLESS_EXA_SOURCE_ID]
    assert all(not slot.preferred for slot in slots)
    assert slots[0].source_id == XAI


def test_prefer_native_tries_the_turns_own_google_search_executor_before_the_saved_order(tmp_path):
    evidence = _evidence(tmp_path)
    on = freeze_turn_tools(_config(), evidence=evidence, spec_for=hosted_tool_spec, primary_source_id=ANTIGRAVITY, primary_model_id="gemini-4-neon-high")
    on_slots = [slot for slot in on.executors["web_search"] if slot.source_id != KEYLESS_EXA_SOURCE_ID]
    assert [(slot.source_id, slot.model_id, slot.preferred) for slot in on_slots] == [
        (ANTIGRAVITY, "gemini-3.5-flash-lite", True),
        (XAI, "grok-4.20-0309-non-reasoning", False),
    ]
    off = freeze_turn_tools(
        _config(prefer_native=False), evidence=evidence, spec_for=hosted_tool_spec, primary_source_id=ANTIGRAVITY, primary_model_id="gemini-4-neon-high",
    )
    off_slots = [slot for slot in off.executors["web_search"] if slot.source_id != KEYLESS_EXA_SOURCE_ID]
    assert [(slot.source_id, slot.preferred) for slot in off_slots] == [(XAI, False), (ANTIGRAVITY, False)]


@pytest.mark.parametrize(
    ("engine", "has_antigravity"),
    [("model-hub-engine-v8.1.28-3", True), ("model-hub-engine-v8.1.28-2", False)],
    ids=["engine-3", "engine-2"],
)
def test_other_source_turn_keeps_saved_order_and_appends_antigravity_last(tmp_path, engine, has_antigravity):
    anthropic = _source(
        "src_anth00001", kind="subscription", vendor="anthropic", protocol="anthropic",
        models=("claude-opus-5-5", "claude-haiku-4-5"),
    )
    gemini_key = _source(
        "src_gemkey0001", kind="api_key", vendor="gemini", protocol="google",
        models=("gemini-4-neon-high", "gemini-3.5-flash-lite"),
    )
    config = _config_with([anthropic, _antigravity(), gemini_key, _xai()])
    config.hosted_tools["web_search"] = replace(
        config.hosted_tools["web_search"], executor_order=(XAI, "src_gemkey0001"),
    )
    evidence = HostedEvidence(CapabilityEvidenceStore(tmp_path / "evidence.json"), engine, "avibe")
    turn = freeze_turn_tools(
        config, evidence=evidence, spec_for=hosted_tool_spec,
        primary_source_id=anthropic.id, primary_model_id="claude-opus-5-5",
    )
    slots = [slot for slot in turn.executors["web_search"] if slot.source_id != KEYLESS_EXA_SOURCE_ID]
    expected = [
        (XAI, "grok-4.20-0309-non-reasoning"), ("src_gemkey0001", "gemini-3.5-flash-lite"),
        (anthropic.id, "claude-haiku-4-5"),
    ]
    if has_antigravity:
        expected.append((ANTIGRAVITY, "gemini-3.5-flash-lite"))
    assert [(slot.source_id, slot.model_id) for slot in slots] == expected
    assert all(not slot.preferred for slot in slots)


@pytest.mark.parametrize("kind,vendor", [("api_key", "openai"), ("api_key", "custom"), ("subscription", "openai")])
@pytest.mark.parametrize("prefers,own_row,runs", [
    (True, True, [("src_openai0001", True), (XAI, False)]),
    (True, False, [(XAI, False)]),
    (False, True, [(XAI, False), ("src_openai0001", False)]),
])
def test_gpt_searches_apart_on_its_own_source_so_that_it_keeps_what_it_found(tmp_path, kind, vendor, prefers, own_row, runs):
    """Seen in nine of nine chats: the answer was right, and the next step took it back, for OpenAI returns no content."""
    openai = _source("src_openai0001", kind=kind, vendor=vendor, protocol="openai_responses", models=("gpt-6.3-astra", "gpt-6-luna"))
    config, evidence = _config_with([openai, _xai()], prefer_native=prefers), _evidence(tmp_path)
    if not own_row:
        config.hosted_tools["web_search"] = replace(config.hosted_tools["web_search"], executors={openai.id: ModelHubExecutorSettings(enabled=False)})
    turn = freeze_turn_tools(config, evidence=evidence, spec_for=hosted_tool_spec, primary_source_id=openai.id, primary_model_id="gpt-6.3-astra")
    slots = [slot for slot in turn.executors["web_search"] if slot.source_id != KEYLESS_EXA_SOURCE_ID and slot.enabled]
    assert [(slot.source_id, slot.preferred) for slot in slots] == runs
    # With the model that would have searched itself; for other chats the Source keeps its light one.
    assert [slot.model_id for slot in slots if slot.source_id == openai.id] == (["gpt-6.3-astra"] if runs[0][1] else ["gpt-6-luna"] if own_row else [])
    hop = hop_hosted_tools(turn, openai, "gpt-6.3-astra", evidence=evidence, spec_for=hosted_tool_spec)["web_search"]
    assert hop == {"native": "unsupported", "replay": "unsupported"}
    # Others keep their own: what Claude finds comes back with its answer.
    claude = _source("src_claude0001", kind="api_key", vendor="anthropic", protocol="anthropic", models=("claude-opus-5-6",))
    other = hop_hosted_tools(turn, claude, "claude-opus-5-6", evidence=evidence, spec_for=hosted_tool_spec)["web_search"]
    assert other["native"] == ("assumed" if prefers else "unsupported")


def test_a_model_the_source_does_not_list_searches_with_the_light_one(tmp_path):
    """A key serves models it does not list, but an executor runs only on a listed one."""
    openai = _source("src_openai0001", kind="api_key", vendor="openai", protocol="openai_responses", models=("gpt-6-luna",))
    turn = freeze_turn_tools(_config_with([openai]), evidence=_evidence(tmp_path), spec_for=hosted_tool_spec, primary_source_id=openai.id, primary_model_id="gpt-6.3-astra")
    first = turn.executors["web_search"][0]
    assert (first.source_id, first.model_id, first.preferred) == (openai.id, "gpt-6-luna", True)


def test_gpt_keeps_its_own_search_when_nothing_else_can_search(tmp_path):
    openai = _source("src_openai0001", kind="api_key", vendor="openai", protocol="openai_responses", models=("gpt-6.3-astra",))
    evidence = _evidence(tmp_path)
    turn = freeze_turn_tools(_config_with([openai]), evidence=evidence, spec_for=hosted_tool_spec, primary_source_id=openai.id, primary_model_id="gpt-6.3-astra")
    turn = replace(turn, executors={**turn.executors, "web_search": tuple(replace(slot, enabled=False) for slot in turn.executors["web_search"])})
    hop = hop_hosted_tools(turn, openai, "gpt-6.3-astra", evidence=evidence, spec_for=hosted_tool_spec)["web_search"]
    assert hop["native"] == "assumed"


def test_turning_off_the_antigravity_tools_row_disables_own_source_preference(tmp_path):
    """The Tools row's off switch disables this executor: it is not preferred and the existing model-executor
    convention keeps it at the end of the frozen chain disabled, where SearchChain skips it as disabled."""
    evidence = _evidence(tmp_path)
    config = _config()
    config.hosted_tools["web_search"] = replace(
        config.hosted_tools["web_search"], executors={ANTIGRAVITY: ModelHubExecutorSettings(enabled=False)},
    )
    turn = freeze_turn_tools(
        config, evidence=evidence, spec_for=hosted_tool_spec,
        primary_source_id=ANTIGRAVITY, primary_model_id="gemini-4-neon-high",
    )
    assert all(not slot.preferred for slot in turn.executors["web_search"])
    slots = [slot for slot in turn.executors["web_search"] if slot.source_id != KEYLESS_EXA_SOURCE_ID]
    assert [(slot.source_id, slot.enabled) for slot in slots] == [(XAI, True), (ANTIGRAVITY, False)]


def test_engine_2_tools_page_has_no_antigravity_executor_row(tmp_path):
    evidence = HostedEvidence(
        CapabilityEvidenceStore(tmp_path / "evidence.json"), "model-hub-engine-v8.1.28-2", "avibe",
    )
    status = hosted_tools_status(
        _config(), evidence=evidence, spec_for=hosted_tool_spec, image_price=lambda *_args: None,
    )
    web = next(tool for tool in status["tools"] if tool["name"] == "web_search")
    assert ANTIGRAVITY not in web["effective_order"]
    assert all(candidate["source_id"] != ANTIGRAVITY for candidate in web["executor_candidates"])


def test_engine_3_tools_page_lists_antigravity_last_and_enabled(tmp_path):
    evidence = _evidence(tmp_path)
    status = hosted_tools_status(
        _config(), evidence=evidence, spec_for=hosted_tool_spec, image_price=lambda *_args: None,
    )
    web = next(tool for tool in status["tools"] if tool["name"] == "web_search")
    effective = [source_id for source_id in web["effective_order"] if source_id != KEYLESS_EXA_SOURCE_ID]
    assert effective[-1] == ANTIGRAVITY
    row = next(candidate for candidate in web["executor_candidates"] if candidate["source_id"] == ANTIGRAVITY)
    assert row["model_id"] == "gemini-3.5-flash-lite"
    assert row["settings"]["enabled"] is True


def test_a_source_filtered_turn_keeps_only_the_function_and_its_saved_order(tmp_path):
    evidence = _evidence(tmp_path)
    config = _config()
    turn = freeze_turn_tools(
        config, evidence=evidence, spec_for=hosted_tool_spec, source_filter=True, primary_source_id=ANTIGRAVITY, primary_model_id="gemini-4-neon-high",
    )
    assert turn.prefer_native is False
    slots = [slot for slot in turn.executors["web_search"] if slot.source_id != KEYLESS_EXA_SOURCE_ID]
    assert [(slot.source_id, slot.preferred) for slot in slots] == [(XAI, False), (ANTIGRAVITY, False)]
    assert hop_hosted_tools(
        turn, _antigravity(), "gemini-4-neon-high", evidence=evidence, spec_for=hosted_tool_spec,
    )["web_search"] == {"native": "unsupported", "replay": "unsupported"}


class _HangingHandle:
    stream = None
    outcome_available = True
    observed = None

    def __init__(self, entered: asyncio.Event | None = None) -> None:
        self.entered = entered

    async def close_stream(self) -> None:
        return None

    async def outcome(self):
        if self.entered is not None:
            self.entered.set()
        await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_a_hung_preferred_search_falls_back_within_the_chain_deadline(tmp_path, monkeypatch):
    from core.handlers.model_hub import service_hosted_tools
    from tests.test_model_hub_hosted_executor import WEB_ANSWER, WEB_CALL, _call, _responses
    from tests.test_model_hub_l3 import LiveInvokeHandle, _outcome
    from tests.test_model_hub_vibey_consumer import _vibey_service

    hung = asyncio.Event()
    handles = {
        ANTIGRAVITY: _HangingHandle(hung),
        XAI: LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, source_id=XAI), _responses(WEB_CALL, WEB_ANSWER)),
    }
    service = _vibey_service(tmp_path, [_antigravity(), _xai()])
    service.engine_stamp = "model-hub-engine-v8.1.28-3"
    service.store.config.hosted_tools["web_search"] = ModelHubHostedToolConfig(
        enabled=True, executor_order=(XAI,), prefer_native=True,
    )

    async def invoke(source_id, model_id, request, _stream, origin, *, on_admitted=None):
        if on_admitted is not None:
            on_admitted()
        service.adapter.invocations.append((source_id, model_id, origin))
        service.adapter.requests.append(request)
        return handles[source_id]

    monkeypatch.setattr(service.adapter, "invoke", invoke)

    async def expire_once_hung(aw, timeout):
        if hung.is_set() or timeout is None or timeout <= 0 or timeout > search_chain_module.ATTEMPT_SECONDS:
            return await asyncio.wait_for(aw, timeout=timeout)
        task = asyncio.ensure_future(aw)
        hung_wait = asyncio.create_task(hung.wait())
        try:
            done, _ = await asyncio.wait({task, hung_wait}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                return task.result()
            return await asyncio.wait_for(task, timeout=0)
        except BaseException:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            raise
        finally:
            if not hung_wait.done():
                hung_wait.cancel()
            await asyncio.gather(hung_wait, return_exceptions=True)

    class _AsyncioProxy:
        wait_for = staticmethod(expire_once_hung)

        def __getattr__(self, name):
            return getattr(asyncio, name)

    monkeypatch.setattr(service_hosted_tools, "asyncio", _AsyncioProxy())
    status, answer = await asyncio.wait_for(
        _call(service, "web_search", {"arguments": {"query": "CLIProxyAPI latest release"}}),
        timeout=5.0,
    )
    assert status == 200, answer
    assert answer["record"]["status"] == "completed"
    assert [entry[0] for entry in service.adapter.invocations] == [ANTIGRAVITY, XAI]
    assert answer["execution"]["executor_source_id"] == XAI


@pytest.mark.asyncio
async def test_preferred_search_success_records_the_source_name_not_exa(tmp_path):
    from tests.test_model_hub_hosted_executor import GEMINI_SEARCH, _call
    from tests.test_model_hub_l3 import LiveInvokeHandle, _outcome
    from tests.test_model_hub_vibey_consumer import _vibey_service

    service = _vibey_service(tmp_path, [_antigravity()], handles=[
        LiveInvokeHandle(
            _outcome(RawOutcomeKind.SUCCESS, source_id=ANTIGRAVITY), (json.dumps(GEMINI_SEARCH).encode(),),
        ),
    ])
    service.engine_stamp = "model-hub-engine-v8.1.28-3"
    service.store.config.hosted_tools["web_search"] = ModelHubHostedToolConfig(
        enabled=True, executor_order=(KEYLESS_EXA_SOURCE_ID,), prefer_native=True,
    )
    status, answer = await _call(service, "web_search", {"arguments": {"query": "CLIProxyAPI latest release"}})
    assert status == 200, answer
    assert answer["record"]["status"] == "completed"
    assert service.adapter.invocations == [(ANTIGRAVITY, "gemini-3.5-flash-lite", "vibey")]
    assert [(attempt["source_id"], attempt["label"], attempt["outcome"]) for attempt in answer["record"]["attempts"]] == [
        (ANTIGRAVITY, "Gemini", "completed"),
    ]
    assert "Exa" not in json.dumps(answer, ensure_ascii=False)


@pytest.mark.asyncio
async def test_a_rejected_preferred_search_falls_back_to_the_saved_order(tmp_path):
    from tests.test_model_hub_hosted_executor import WEB_ANSWER, WEB_CALL, _call, _responses
    from tests.test_model_hub_l3 import InvokeHandle, LiveInvokeHandle, _outcome
    from tests.test_model_hub_vibey_consumer import _vibey_service

    service = _vibey_service(tmp_path, [_antigravity(), _xai()], handles=[
        InvokeHandle(_outcome(RawOutcomeKind.HTTP_ERROR, status=403, code="permission_error", source_id=ANTIGRAVITY)),
        LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, source_id=XAI), _responses(WEB_CALL, WEB_ANSWER)),
    ])
    service.engine_stamp = "model-hub-engine-v8.1.28-3"
    service.store.config.hosted_tools["web_search"] = ModelHubHostedToolConfig(
        enabled=True, executor_order=(XAI,), prefer_native=True,
    )
    status, answer = await _call(service, "web_search", {"arguments": {"query": "CLIProxyAPI latest release"}})
    assert status == 200, answer
    assert answer["record"]["status"] == "completed"
    assert [entry[0] for entry in service.adapter.invocations] == [ANTIGRAVITY, XAI]
    assert answer["execution"]["executor_source_id"] == XAI
