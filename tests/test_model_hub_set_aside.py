"""Read an unfamiliar Source without authorizing it, editing it, or retiring its grant."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from config import paths
from config.v2_config import ModelHubRouteConfig, ModelHubRouteHopConfig, ModelHubSourceConfig, V2Config
from core.handlers.model_hub.config_store import V2ModelHubConfigStore
from core.handlers.model_hub.resolver import resolve_model_hub_turn
from tests.test_model_hub_resolution import _service, _source


A, B, C, D = (f"src_{letter * 8}" for letter in "abcd")


def _document(ids, hidden, *, route=None, order=None):
    config = V2Config.default()
    hub = config.model_hub
    agent = hub.agents["codex"]
    model = agent.models[0].id
    hub.sources = [_source(s, (model,), vendor="openai", credential_ref=f"cred_{s}") for s in ids]
    agent.sources.order = list(order or ids)
    agent.routes[model] = ModelHubRouteConfig(tuple(ModelHubRouteHopConfig(s, model) for s in route or ids))
    config.show_duration = True
    path = paths.get_config_path()
    config.save(path)
    payload = json.loads(path.read_bytes())
    original = []
    for source in payload["model_hub"]["sources"]:
        if source["id"] in hidden:
            source["display_name"] = "新 Source"
            if source["id"] == B:
                source["future"] = {"sources": ["}]", "do-not-publish"]}
            else:
                source["billing"] = "future_billing"
            original.append(source)
    path.write_bytes(json.dumps(payload, ensure_ascii=False, separators=(", ", " : ")).encode())
    return path, model, original


def _upgrade(path, monkeypatch, original):
    parse = ModelHubSourceConfig.from_payload
    accepted = []

    def newer(cls, payload, **kwargs):
        if "future" in payload or payload.get("billing") == "future_billing":
            accepted.append(payload)
            payload = {**payload, "billing": "metered"}
            payload.pop("future", None)
        return parse(payload, **kwargs)

    for source in original:
        assert json.dumps(source, ensure_ascii=False, separators=(", ", " : ")).encode() in path.read_bytes()
    monkeypatch.setattr(ModelHubSourceConfig, "from_payload", classmethod(newer))
    # A different file revision simulates the next process's cold read.
    upgraded = path.with_name("upgraded.json")
    upgraded.write_bytes(path.read_bytes())
    loaded = V2Config.load(upgraded, recover=False)
    assert accepted == original
    return loaded.model_hub.agents["codex"]


@pytest.mark.parametrize("ids,hidden,edit,expected", [
    ((A, B, D), (B,), False, (A, B, D)),
    ((A, C, D), (C,), False, (A, C, D)),
    ((B,), (B,), False, (B,)),
    ((A, B, C, D), (B, C), False, (A, B, C, D)),
    ((A, B, C, D), (B, C), True, (D, B, C, A)),
])
def test_downgrade_preserves_source_bytes_and_placements(ids, hidden, edit, expected, monkeypatch):
    path, model, original = _document(ids, hidden)
    loaded = V2Config.load(path)
    hub = loaded.model_hub
    assert hub.enabled and loaded.show_duration and not loaded.load_warnings
    live = [s for s in ids if s not in hidden]
    assert [s.id for s in hub.sources] == live
    assert [(s.id, s.display_name, s.reason) for s in hub.set_aside_sources] == [
        (s, "新 Source", "set_aside") for s in hidden
    ]
    assert "do-not-publish" not in json.dumps(hub.document_fields(private=False))
    assert hub.effective_source_order("codex") == live
    resolution = resolve_model_hub_turn(hub, "codex", model)
    assert [s.id for s in resolution.matching_sources] == live
    assert resolution.route_origin == "manual"
    if not live:
        assert resolution.channel == "unavailable" and resolution.route_reason == "set_aside"
    with pytest.raises(ValueError):
        V2Config.from_payload(json.loads(path.read_bytes()))
    loaded.save(path)
    store = V2ModelHubConfigStore()
    edited = V2Config.load(path).model_hub
    if edit:
        agent = edited.agents["codex"]
        agent.sources.order.reverse()
        agent.routes[model].hops = tuple(reversed(agent.routes[model].hops))
    store.save(edited)
    assert store.load().set_aside_sources == hub.set_aside_sources
    upgraded = _upgrade(path, monkeypatch, original)
    assert tuple(upgraded.sources.order) == expected
    assert tuple(h.source_id for h in upgraded.routes[model].hops) == expected


@pytest.mark.asyncio
async def test_only_manual_hop_does_not_fall_through_until_explicit_reset(tmp_path, monkeypatch):
    path, model, original = _document((A, B), (B,), route=(B,))
    service, _, _ = _service(tmp_path, V2Config.load(path).model_hub)
    service.store = V2ModelHubConfigStore()
    before = service.store.load()
    assert resolve_model_hub_turn(before, "codex", model).route_reason == "set_aside"
    chain = service.agent_chain("codex", model)
    assert chain["current"] is None and chain["route_reason"] == "set_aside"
    assert chain["manual_override"] == {"hops": [], "set_aside_source_ids": [B]}
    supply = service._agent_payload(before, before.agents["codex"])
    assert supply["sources"]["set_aside_sources"] == [{"id": B, "display_name": "新 Source", "reason": "set_aside"}]
    from tests.test_model_hub_config import _assert_valid

    _assert_valid("agent-chain.schema.json", chain)
    _assert_valid("agent-supply.schema.json", {**supply, "catalog_models": []})
    assert "do-not-publish" not in json.dumps(supply)
    await service.delete_agent_chain("codex", model)
    assert resolve_model_hub_turn(service.store.load(), "codex", model).source.id == A
    assert model not in _upgrade(path, monkeypatch, original).routes


def test_hidden_order_does_not_choose_other_live_source_after_model_deletion(monkeypatch):
    path, model, original = _document((A, B), (B,), route=(B,), order=(B,))
    config = V2Config.load(path)
    agent = config.model_hub.agents["codex"]
    agent.routes.pop(model)
    resolution = resolve_model_hub_turn(config.model_hub, "codex", model)
    assert resolution.source is None and resolution.route_reason == "set_aside"
    agent.models = [m for m in agent.models if m.id != model]
    agent.removed_model_ids.append(model)
    config.save(path)
    upgraded = _upgrade(path, monkeypatch, original)
    assert model not in upgraded.routes and model not in {m.id for m in upgraded.models}
    assert upgraded.sources.order == [B]


@pytest.mark.asyncio
async def test_live_route_edit_retains_hidden_hops_in_preview_reply_and_disk(tmp_path, monkeypatch):
    path, model, original = _document((A, B, D), (B,))
    service, _, _ = _service(tmp_path, V2Config.load(path).model_hub)
    service.store = V2ModelHubConfigStore()
    draft = {"hops": [{"source_id": sid, "model_id": model} for sid in (D, A)]}
    preview = service.preview_agent_chain("codex", model, {"manual_override": draft})
    result = await service.set_agent_chain("codex", model, draft)
    for view in (preview, result["chain"], service.agent_chain("codex", model)):
        assert view["manual_override"] == {**draft, "set_aside_source_ids": [B]}
    assert [h.source_id for h in _upgrade(path, monkeypatch, original).routes[model].hops] == [D, B, A]


@pytest.mark.asyncio
@pytest.mark.parametrize("dormant", [False, True])
async def test_hidden_manual_route_follows_model_identity_not_catalog_membership(tmp_path, monkeypatch, dormant):
    from config.v2_config import ModelHubBackendModelConfig
    from storage.importer import ensure_sqlite_state

    path, target, original = _document((A, B), (B,), route=(B,))
    doc = json.loads(path.read_bytes())
    agent = doc["model_hub"]["agents"]["opencode"]
    route = doc["model_hub"]["agents"]["codex"]["routes"][target]
    agent["routes"] = {"old": route}
    if not dormant:
        agent["models"] = [ModelHubBackendModelConfig(id="old", native_protocol="openai_responses").to_payload()]
    path.write_bytes(json.dumps(doc, ensure_ascii=False, separators=(", ", " : ")).encode())
    store = V2ModelHubConfigStore()
    if dormant:
        store.save(store.load())
        key = "old"
    else:
        ensure_sqlite_state()
        service, _, _ = _service(tmp_path, store.load())
        service.store = store
        await service.set_agent_models("opencode", agent["models"], [{**agent["models"][0], "id": "new"}], renames={"old": "new"})
        key = "new"
    assert resolve_model_hub_turn(store.load(), "opencode", key).route_reason == "set_aside"
    assert json.loads(path.read_bytes())["model_hub"]["agents"]["opencode"]["routes"] == {key: route}
    _upgrade(path, monkeypatch, original)


@pytest.mark.parametrize("order,live", [([B, A], (A,)), ([B], ())])
def test_startup_migration_and_settings_round_trip_keep_private_entries(monkeypatch, order, live):
    from vibe.api import config_to_payload

    path, model, original = _document((A, B), (B,), route=(B,))
    doc = json.loads(path.read_bytes())
    doc["memory"] = {}
    doc["model_hub_target_health"] = {B: {"identity": "future"}}
    tool = {"enabled": True, "executor_order": order, "executor_order_kinds": {B: "model"}, "prefer_native": False}
    doc["model_hub"]["hosted_tools"] = {"web_search": tool}
    path.write_bytes(json.dumps(doc, ensure_ascii=False, separators=(", ", " : ")).encode())
    config = V2Config.load(path, persist_migrations=True, recover=False)
    assert "memory" not in json.loads(path.read_bytes())
    assert config.model_hub.hosted_tools["web_search"].executor_order == live
    store = V2ModelHubConfigStore()
    store.save(store.load())
    saved = store.load().hosted_tools["web_search"]
    assert saved.enabled and not saved.prefer_native and saved.executor_order == live
    config = V2Config.load(path, recover=False)
    settings = V2Config.from_payload(config_to_payload(config, include_internal=True, include_secrets=True))
    settings.inherit_load_diagnostics(config)
    settings.save(path)
    document = json.loads(path.read_bytes())
    assert document["model_hub_target_health"][B] == {"identity": "future"}
    assert document["model_hub"]["hosted_tools"]["web_search"] == tool
    assert _upgrade(path, monkeypatch, original).routes[model].hops[0].source_id == B


@pytest.mark.asyncio
async def test_only_hidden_executor_order_survives_other_edits_but_not_explicit_reset(tmp_path):
    from core.handlers.model_hub.config_store import ModelHubError

    path, _, _ = _document((A, B), (B,))
    doc = json.loads(path.read_bytes())
    tool = {"enabled": True, "executor_order": [B], "executor_order_kinds": {B: "model"}}
    doc["model_hub"]["hosted_tools"] = {"web_search": tool}
    path.write_text(json.dumps(doc))
    service, _, _ = _service(tmp_path, V2Config.load(path).model_hub)
    service.store = V2ModelHubConfigStore()
    with pytest.raises(ModelHubError) as exc:
        await service.set_hosted_tool("web_search", {"executor_order": []})
    assert exc.value.code == "invalid_parameter"
    await service.set_hosted_tool("web_search", {"prefer_native": False})
    assert json.loads(path.read_bytes())["model_hub"]["hosted_tools"]["web_search"] == {**tool, "prefer_native": False}
    await service.set_hosted_tool("web_search", {"executor_order": None})
    assert json.loads(path.read_bytes())["model_hub"]["hosted_tools"]["web_search"] == {
        "enabled": True, "prefer_native": False,
    }


@pytest.mark.parametrize("shared", ["native_vendor", "client_nonce"])
@pytest.mark.parametrize("pending_write", [False, True])
def test_existing_neighbor_of_hidden_source_does_not_block_startup_or_settings_save(shared, pending_write):
    path, _, _ = _document((A, B), (B,))
    doc = json.loads(path.read_bytes())
    live, hidden = doc["model_hub"]["sources"]
    for row in (live, hidden):
        if shared == "native_vendor":
            row.update(supply_channel="native_cli", credential_ref=None, kind="subscription", billing="monthly")
        else:
            row["client_nonce"] = "scn_" + "a" * 26
    if pending_write:
        doc["memory"] = {}
    path.write_bytes(json.dumps(doc, ensure_ascii=False).encode())
    config = V2Config.load(path, persist_migrations=True, recover=False)
    assert [s.id for s in config.model_hub.sources] == [A]
    assert [s.id for s in config.model_hub.set_aside_sources] == [B]
    assert "memory" not in json.loads(path.read_bytes())
    config.show_duration = False
    config.save(path)
    again = V2Config.load(path, recover=False)
    assert not again.show_duration and [s.id for s in again.model_hub.sources] == [A]
    saved = path.read_bytes()
    assert json.dumps(hidden, ensure_ascii=False).encode() in saved

    # A replacement with a new identity still cannot claim the reserved slot.
    again.model_hub.sources[0].id = D
    again.model_hub.agents["codex"].sources.order = [D]
    again.model_hub.agents["codex"].routes.clear()
    with pytest.raises(ValueError, match="Source identity already reserved"):
        again.save(path)
    assert path.read_bytes() == saved


@pytest.mark.asyncio
async def test_empty_projection_unbinds_without_retiring_engine_key(tmp_path, monkeypatch):
    from vibe.model_hub_runtime.state import EngineStateStore

    engine = EngineStateStore(tmp_path / "engine")
    ref = engine.store_api_key("fixture-only", vendor="openai", protocol="openai_responses")
    path, _, _ = _document((B,), (B,))
    document = json.loads(path.read_bytes())
    row = document["model_hub"]["sources"][0]
    row["credential_ref"] = ref
    row.pop("future")
    path.write_text(json.dumps(document))
    service, _, adapter = _service(tmp_path, V2Config.load(path).model_hub)
    engine.sync_sources(service._bindings(service.store.load()))
    assert engine.get_source(B).credential_ref == ref
    row["future"] = True
    path.write_text(json.dumps(document))
    service.store = V2ModelHubConfigStore()
    monkeypatch.setattr(adapter, "sync_sources", AsyncMock(side_effect=engine.sync_sources))
    monkeypatch.setattr(adapter, "revoke_credential", AsyncMock(side_effect=engine.revoke_credential))
    await service._ensure_engine_synced()
    assert engine.list_sources() == []
    service.revocations.add(B, ref)
    await service._ensure_engine_synced()
    assert not service.revocations.list()
    assert engine.read_api_key(ref) == "fixture-only"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", [
    "revoke_credential", "revoke_search_credential", "revoke_api_key_credential", "cleanup_orphaned_oauth_material",
])
async def test_cleanup_respects_hidden_ownership_even_under_a_different_journal_id(tmp_path, operation):
    path, _, _ = _document((B,), (B,))
    service, _, adapter = _service(tmp_path, V2Config.load(path).model_hub)
    retire = AsyncMock(return_value=True)
    setattr(adapter, operation, retire)
    ref = f"cred_{B}"
    service.revocations.add(A, ref, operation=operation)
    service.revocations.add(A, "cred_orphan", operation=operation)
    await service._ensure_engine_synced()
    assert not service.revocations.list()
    retire.assert_awaited_once_with("cred_orphan")
    if operation == "cleanup_orphaned_oauth_material":
        await service._cleanup_orphaned_hub_material(B, ref)
    else:
        assert await service._rollback_credential(B, ref, operation=operation)
    retire.assert_awaited_once_with("cred_orphan")


@pytest.mark.parametrize(
    ("hidden", "route", "order", "names", "expected_zh", "expected_en"),
    [
        (
            (B,),
            (B,),
            None,
            {B: "新供应商"},
            "新供应商",
            "新供应商",
        ),
        (
            (B, C),
            (B, C),
            None,
            {B: "供应商甲", C: "供应商乙"},
            "供应商甲、供应商乙",
            "供应商甲, 供应商乙",
        ),
        (
            (B,),
            None,
            (B,),
            {B: ""},
            "未命名的供应商",
            "Unnamed provider",
        ),
    ],
)
def test_set_aside_turn_outcome_copy_hold_and_event(
    tmp_path, hidden, route, order, names, expected_zh, expected_en,
):
    from types import SimpleNamespace

    from core.handlers.model_hub.provenance import (
        no_candidate_decision,
        outcome_holds_input,
        produce_turn_outcome,
        render_turn_outcome_copy,
        supply_interruption_reason,
        turn_outcome_failing_source_id,
    )
    from modules.agents.model_hub import (
        ModelHubRuntimeRouter,
        _hold_unrunnable_input,
        refusal_fixed_in_models,
    )

    ids = (A, B, C)
    path, model, _ = _document(ids, hidden, route=route, order=order)
    doc = json.loads(path.read_bytes())
    if route is None:
        doc["model_hub"]["agents"]["codex"]["routes"].pop(model, None)
    for row in doc["model_hub"]["sources"]:
        if row["id"] in names:
            if names[row["id"]]:
                row["display_name"] = names[row["id"]]
            else:
                row.pop("display_name", None)
    path.write_bytes(json.dumps(doc, ensure_ascii=False, separators=(", ", " : ")).encode())

    config = V2Config.load(path).model_hub
    resolution = resolve_model_hub_turn(config, "codex", model)
    assert resolution.route_reason == "set_aside"
    assert no_candidate_decision(config, resolution) == "turn.no_candidate.set_aside"
    assert supply_interruption_reason(config, resolution) == "set_aside"

    outcome = produce_turn_outcome("turn.no_candidate.set_aside", config=config, resolution=resolution)
    assert outcome_holds_input(outcome) is True
    assert refusal_fixed_in_models(outcome=outcome) is True
    assert turn_outcome_failing_source_id(outcome) is None
    if len(hidden) > 1:
        assert render_turn_outcome_copy(outcome, "zh") == (
            f"模型 {model} 现在用不了：供应商 {expected_zh} 可能是在更新的 Avibe 里设置的，"
            "当前版本不认识它们。更新 Avibe 通常就能恢复，也可以先换一个模型。"
        )
        assert render_turn_outcome_copy(outcome, "en") == (
            f"Model {model} can't be used right now: the providers {expected_en} may have been set up in a newer Avibe, "
            "and this version doesn't recognize them. Updating Avibe usually brings them back, or choose another model for now."
        )
    else:
        assert render_turn_outcome_copy(outcome, "zh") == (
            f"模型 {model} 现在用不了：供应商 {expected_zh} 可能是在更新的 Avibe 里设置的，"
            "当前版本不认识它。更新 Avibe 通常就能恢复，也可以先换一个模型。"
        )
        assert render_turn_outcome_copy(outcome, "en") == (
            f"Model {model} can't be used right now: the provider {expected_en} may have been set up in a newer Avibe, "
            "and this version doesn't recognize it. Updating Avibe usually brings it back, or choose another model for now."
        )

    from core.native_dispatch_phase import (
        DISPATCH_PHASE_PREWRITE,
        prewrite_failure_evidence,
        set_dispatch_phase,
    )

    service, _, _ = _service(tmp_path, config)
    service.store = V2ModelHubConfigStore()
    router = ModelHubRuntimeRouter(service=service)
    err = asyncio.run(router._no_candidate_error(backend="codex", requested_model=model, process_scope="codex:p1", turn_id="turn-1"))
    ctx = SimpleNamespace(platform_specific={})
    set_dispatch_phase(ctx, DISPATCH_PHASE_PREWRITE)
    _hold_unrunnable_input(ctx, err)
    assert prewrite_failure_evidence(ctx) == {
        "reason": "model_hub_route_set_aside",
        "requires_explicit_retry": True,
        "until_a_model": True,
    }
    events = service.events.list(limit=5)
    assert events and events[0]["kind"] == "supply_interrupted" and events[0]["reason"] == "set_aside"
    assert "当前版本用不了" in events[0]["human_zh"]
    assert "Not usable in this version" in events[0]["human_en"]


@pytest.mark.asyncio
async def test_vibey_preflight_and_bot_supply_when_only_set_aside_source_exists(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from config.v2_config import ModelHubBackendModelConfig, hub_supply_block
    from core.handlers.model_hub.bot_supply import read_bot_supply
    from modules.agents.model_hub import ModelHubRuntimeRouter, refusal_fixed_in_models
    from modules.agents.vibey.agent import VibeyAgent
    from storage.importer import ensure_sqlite_state

    ensure_sqlite_state()
    path, _, _ = _document((B,), (B,), route=(B,), order=(B,))
    doc = json.loads(path.read_bytes())
    vibey_model = "gpt-future"
    base_cfg = V2Config.default()
    base_cfg.model_hub.agents["vibey"].models = [ModelHubBackendModelConfig(id=vibey_model)]
    vibey_payload = base_cfg.model_hub.agents["vibey"].to_payload()
    vibey_payload["sources"] = {"order": [B]}
    vibey_payload["routes"] = {vibey_model: {"hops": [{"source_id": B, "model_id": vibey_model}]}}
    doc["model_hub"]["agents"]["vibey"] = vibey_payload
    path.write_bytes(json.dumps(doc, ensure_ascii=False, separators=(", ", " : ")).encode())

    loaded = V2Config.load(path, recover=False)
    config = loaded.model_hub
    assert hub_supply_block("vibey", config) == "set_aside"

    service, _, _ = _service(tmp_path, config)
    service.store = V2ModelHubConfigStore()
    router = ModelHubRuntimeRouter(service=service)
    err = await router._no_candidate_error(backend="vibey", requested_model=vibey_model, process_scope="vibey:p1", turn_id="t1")

    emitted: list[dict] = []

    async def fake_emit(_controller, _context, _backend, _message, **kwargs):
        emitted.append(kwargs)

    monkeypatch.setattr("modules.agents.vibey.agent.emit_backend_failure", fake_emit)
    controller = SimpleNamespace(
        config=SimpleNamespace(language="zh"),
        model_hub_service=service,
        vibe_agent_store=None,
    )
    agent = object.__new__(VibeyAgent)
    agent.controller = controller
    agent.config = controller.config
    agent.record_model_hub_native_failure = AsyncMock()
    request = SimpleNamespace(context=SimpleNamespace(platform_specific={}), vibe_agent_id=None, vibe_agent_name=None)
    await VibeyAgent._fail_preflight(agent, request, err)

    assert len(emitted) == 1
    assert emitted[0]["display_text"] == (
        f"❌ 模型 {vibey_model} 现在用不了：供应商 新 Source 可能是在更新的 Avibe 里设置的，"
        "当前版本不认识它。更新 Avibe 通常就能恢复，也可以先换一个模型。"
    )
    assert "还没有模型供应商" not in emitted[0]["display_text"]
    assert refusal_fixed_in_models(cause=emitted[0]["cause"]) is True

    fake_bot = SimpleNamespace(handle="main", agent=SimpleNamespace(model=vibey_model, reasoning_effort=None))
    monkeypatch.setattr("core.handlers.model_hub.bot_supply.list_bots_by_recent_use", lambda _conn, visible_only=True: [fake_bot])
    bot_rows = read_bot_supply(service, service.recovery, {})
    assert bot_rows == [
        {
            "handle": "main",
            "model": vibey_model,
            "reasoning_effort": None,
            "state": "interrupted",
            "reason": "set_aside",
            "retry_at": None,
            "action_source": None,
            "current_source": None,
            "usual": None,
        }
    ]
