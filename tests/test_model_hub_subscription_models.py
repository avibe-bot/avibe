import pytest

from config.v2_config import ModelHubConfig
from core.handlers.model_hub.service import ModelHubError
from tests.test_model_hub_resolution import _service, _source


@pytest.mark.asyncio
async def test_subscription_lists_append_ordinary_provider_rows_only_to_their_native_hub_menu(tmp_path, monkeypatch):
    """MH-MENU-ADD-001: an automatic provider add saves the row, not its route."""
    codex, claude = "gpt-42-new", "claude-sonnet-42"
    listed = _source("src_listed001", (
        codex, claude, "gpt-42-new-high", "gpt-42-image", "gpt-42-notools", "mirror-42", "gpt-42-retired", "gpt-42-custom",
    ), kind="subscription", vendor="openai")
    listed.models[0].display_name = "Subscription label"
    listed.models[-2].retired = True
    listed.models[-1].provenance = "manual"
    key = _source("src_keyonly01", ("gpt-42-key",), vendor="openai")
    unassigned = _source("src_notadded1", ("gpt-42-unassigned",), kind="subscription", vendor="openai")
    config = ModelHubConfig(sources=[listed, key, unassigned])
    for agent in config.agents.values():
        agent.sources.order = [listed.id, key.id]
    for backend in ("codex", "claude"):
        config.agents[backend].mode = "direct"

    text = {"tool_call": True, "modalities": {"input": ["text"], "output": ["text"]},
            "limit": {"context": 123000, "output": 4000}}
    catalog = {
        "openai": {"models": {
            **dict.fromkeys((codex, "gpt-42-key", "gpt-42-unassigned", "gpt-42-retired", "gpt-42-custom"), text),
            "gpt-42-image": {**text, "modalities": {"input": ["text"], "output": ["image"]}},
            "gpt-42-notools": {**text, "tool_call": False},
        }},
        "anthropic": {"models": {claude: text}},
        "a-reseller": {"models": {"mirror-42": text}},  # Listed here, but its maker is unknown.
    }
    service, store, _ = _service(tmp_path, config)
    service.models_dev_catalog = lambda: catalog
    # The manual picker excludes a withdrawn built-in; through the Hub the subscription still lists it.
    monkeypatch.setattr(service, "_withdrawn_builtin_model_ids", lambda backend: {codex} if backend == "codex" else set())
    before = {backend: [m.to_payload() for m in agent.models] for backend, agent in config.agents.items()}
    assert await service.backfill_subscription_models() == []

    for backend in ("codex", "claude"):
        config.agents[backend].mode = "hub"
    assert set(await service.backfill_subscription_models()) == {"codex", "claude"}
    for backend, added, vendor in (("codex", codex, "openai"), ("claude", claude, "anthropic")):
        agent = store.load().agents[backend]
        *kept, row = agent.models
        assert [m.to_payload() for m in kept] == before[backend]
        assert (row.id, row.origin, row.models_dev_id, row.context_window) == (
            added, "provider", f"{vendor}/{added}", 123000,
        )
        assert added not in agent.routes
    assert store.load().agents["codex"].models[-1].display_name == "Subscription label"
    for backend in ("vibey", "opencode"):
        assert [m.to_payload() for m in store.load().agents[backend].models] == before[backend]
    assert await service.backfill_subscription_models() == []

    # Use the same confirmed removal as Settings while the Source still lists it.
    baseline = service.backend_catalog_models("codex")
    desired = [m for m in baseline if m["id"] != codex]
    with pytest.raises(ModelHubError) as confirmation:
        await service.set_agent_models("codex", baseline, desired)
    plan = confirmation.value.data
    await service.set_agent_models(
        "codex", baseline, desired, force=True,
        confirmed_remove_hops=plan["would_remove_hops"], confirmed_interruptions=plan["would_interrupt"],
    )
    assert await service.backfill_subscription_models() == []
    persisted = store.load().to_payload()
    restarted, store, _ = _service(tmp_path, ModelHubConfig.from_payload(persisted))
    restarted.models_dev_catalog = lambda: catalog
    assert await restarted.backfill_subscription_models() == []
    assert codex not in [m.id for m in store.load().agents["codex"].models]

    # Withdrawing supply is not a menu edit.
    store.load().sources[0].models = []
    assert await restarted.backfill_subscription_models() == []
    assert claude in [m.id for m in store.load().agents["claude"].models]
