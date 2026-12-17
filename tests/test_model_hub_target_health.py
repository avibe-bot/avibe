"""Routing health belongs to the admitted target, not the menu alias or the Source."""

from dataclasses import replace
from datetime import timedelta
from email.utils import format_datetime
import json

import pytest

from config.v2_config import ModelHubRouteConfig, ModelHubRouteHopConfig, V2Config
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.service import ModelHubError
from tests.test_model_hub_l3 import NOW, _outcome, _source
from tests.test_model_hub_retry_policy import clock_service

FABLE, OPUS, SONNET = "claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5"


def _hub(tmp_path, kind, *outcomes):
    source = _source("src_target01", "Provider", vendor="anthropic", protocol="anthropic", model_id=FABLE)
    source.models.extend(replace(source.models[0], id=name) for name in (OPUS, SONNET))
    if kind == "subscription":
        source = replace(source, kind=kind, billing="monthly")
    return clock_service(tmp_path, sources=[source], outcomes=list(outcomes))


def _error(status, code=None, **facts):
    return replace(
        _outcome(RawOutcomeKind.HTTP_ERROR, status=status, code=code, source_id="src_target01"),
        response_received_at=NOW,
        model_id=FABLE,
        **facts,
    )


@pytest.mark.parametrize("kind", ["api_key", "subscription"])
@pytest.mark.parametrize(
    "failure,health",
    [
        (_error(503, upstream_detail="No available accounts"), "cooldown"),
        (_error(429), "cooldown"),
        (_error(429, "usage_limit_reached"), "cooldown"),
        (_error(408, "invalid_request_error"), "cooldown"),
        (_outcome(RawOutcomeKind.NETWORK_ERROR), "backoff"),
        (_error(401), "needs_action"),
        (_error(403, "account_banned"), "needs_action"),
        (_error(402, "credit_balance_exhausted"), "needs_action"),
        (_error(403, "api_key_revoked"), "needs_action"),
        (_error(403, "usage_not_included"), "needs_action"),
        (_error(429, "organization_spend_limit_exceeded"), "needs_action"),
        (_error(302), "error"),
    ],
)
async def test_request_failure_only_excludes_the_resolved_target(tmp_path, kind, failure, health):
    hub, _ = _hub(tmp_path, kind, failure, _outcome(RawOutcomeKind.SUCCESS), _outcome(RawOutcomeKind.SUCCESS))
    with pytest.raises(ModelHubError):
        await hub.resolve(backend="claude", model_id="fable", request={})
    for name in (OPUS, SONNET):
        assert hub.agent_chain("claude", name)["supply_state"] == "ok"
        assert (await hub.resolve(backend="claude", model_id=name, request={})).model_id == name
    assert hub.agent_chain("claude", FABLE)["chain"][0]["health"] == health
    assert hub.list_sources()[0]["state"]["status"] == "standby"


@pytest.mark.parametrize(
    "facts,seconds",
    [
        ({"retry_after": str(54 * 3600)}, 600),
        ({"retry_after": format_datetime(NOW + timedelta(hours=54))}, 600),
        ({"retry_after_ms": 54 * 3600000}, 600),
        *[
            (
                {
                    "claude_rate_limit_headers": (
                        (f"anthropic-ratelimit-unified-{window}-status", "rejected"),
                        (f"anthropic-ratelimit-unified-{window}-reset", str(int(NOW.timestamp()) + delay)),
                    )
                },
                delay,
            )
            for window, delay in [("5h", 18000), ("7d", 604800)]
        ],
    ],
)
async def test_subscription_advice_bounds_and_scope(tmp_path, facts, seconds):
    hub, _ = _hub(tmp_path, "subscription", _error(429, **facts))
    with pytest.raises(ModelHubError):
        await hub.resolve(backend="claude", model_id=FABLE, request={})
    assert hub.agent_chain("claude", FABLE)["chain"][0]["retry_at"] == (NOW + timedelta(seconds=seconds)).isoformat()
    assert hub.agent_chain("claude", OPUS)["supply_state"] == "ok"


async def test_verified_source_test_recovers_all_targets_and_fences_older_failures(tmp_path):
    success = replace(
        _outcome(RawOutcomeKind.SUCCESS, source_id="src_target01", status=200), model_id=SONNET, recovery_verified=True
    )
    hub, _ = _hub(tmp_path, "api_key", _error(503), _error(401), success)
    for model in (FABLE, OPUS):
        with pytest.raises(ModelHubError):
            await hub.resolve(backend="claude", model_id=model, request={})
    source = hub.store.load().sources[0]
    generation = hub._reserve_settlement_generation(source.id, source=source, model_id=SONNET)
    assert set(source.model_states) == {FABLE, OPUS}
    await hub.probe_source(source.id, {"model": SONNET})
    await hub._settle_fallback_source(
        source,
        await hub._classify_source_outcome(source, _error(503)),
        backend="claude",
        model_id=SONNET,
        settlement_generation=generation,
    )
    assert not hub.store.load().sources[0].model_states
    assert not hub.recovery.annotations(hub.store.load())
    assert all(hub.agent_chain("claude", model)["supply_state"] == "ok" for model in (FABLE, OPUS, SONNET))


async def test_concurrent_sibling_attempts_have_independent_generations_and_half_open_owners(tmp_path):
    hub, clock = _hub(tmp_path, "subscription")
    source = hub.store.load().sources[0]
    targets = (FABLE, OPUS)
    generations = {m: hub._reserve_settlement_generation(source.id, source=source, model_id=m) for m in targets}
    failure = await hub._classify_source_outcome(source, _error(503))
    for model in reversed(targets):
        await hub._settle_fallback_source(
            source, failure, backend="claude", model_id=model, settlement_generation=generations[model]
        )
    assert all(hub.agent_chain("claude", model)["supply_state"] == "waiting" for model in targets)
    clock.advance(30)
    current = hub.store.load().sources[0]
    for model in targets:
        generations[model] = hub._reserve_settlement_generation(source.id, source=current, model_id=model)
        assert hub.recovery.claim(current, model, generations[model])
        assert not hub.recovery.claim(current, model, generations[model] + 100)
    await hub._record_recovery_success(source.id, generations[FABLE], backend="claude", model_id=FABLE)
    assert hub.agent_chain("claude", FABLE)["supply_state"] == "ok"
    assert hub.agent_chain("claude", OPUS)["chain"][0]["recovery"] == "in_flight"
    assert set(hub.store.load().sources[0].model_states) == {OPUS}


async def test_all_targets_revoked_are_visible_without_poisoning_source_or_new_grant(tmp_path):
    hub, _ = _hub(tmp_path, "api_key", *[_error(401) for _ in range(3)])
    for model in (OPUS, SONNET, FABLE):
        with pytest.raises(ModelHubError):
            await hub.resolve(backend="claude", model_id=model, request={})
    assert hub.list_sources()[0]["state"]["detail_key"] == "models.source.needs_action.credential_revoked"
    config = V2Config.default()
    config.model_hub.sources = hub.store.load().sources
    path = tmp_path / "config.json"
    config.save(config_path=path)
    payload = json.loads(path.read_text())
    assert "model_states" not in payload["model_hub"]["sources"][0]
    assert payload["model_hub"]["sources"][0]["state"]["status"] == "standby"
    loaded = V2Config.load(config_path=path)
    assert set(loaded.model_hub.sources[0].model_states) == {OPUS, SONNET, FABLE}
    hub._mark_source_unverified(loaded.model_hub.sources[0])
    assert not loaded.model_hub.sources[0].model_states
    payload["model_hub"]["sources"][0]["credential_ref"] = "other_key"
    assert not V2Config.from_payload(payload).model_hub.sources[0].model_states


async def test_same_walk_fallback_can_use_another_target_on_the_same_source(tmp_path):
    hub, _ = _hub(tmp_path, "api_key", _error(503), _outcome(RawOutcomeKind.SUCCESS))
    hub.store.config.agents["claude"].routes["shared-model"] = ModelHubRouteConfig(
        hops=tuple(ModelHubRouteHopConfig("src_target01", model) for model in (FABLE, OPUS)),
    )
    result = await hub.resolve(backend="claude", model_id="shared-model", request={})
    assert result.model_id == OPUS
    assert hub.agent_chain("claude", FABLE)["supply_state"] == "waiting"


@pytest.mark.parametrize(
    "status,reason",
    [
        ("cooldown", "rate_limited"),
        ("cooldown", "server_error"),
        ("needs_action", "credential_revoked"),
        ("error", "unclassified"),
    ],
)
def test_upgrade_drops_unattributable_request_health(tmp_path, status, reason):
    hub, _ = _hub(tmp_path, "subscription")
    payload = V2Config.default()._persisted_payload()
    source = hub.store.load().sources[0].to_payload()
    source["state"] = {
        "status": status,
        "detail_key": f"models.source.{status}.{reason}",
        "retry_at": "2026-12-19T13:59:59Z" if status == "cooldown" else None,
    }
    payload["model_hub"]["sources"] = [source]
    path = tmp_path / "config.json"
    path.write_text(json.dumps(payload))
    loaded = V2Config.load(config_path=path)
    assert not loaded.load_warnings
    assert loaded.model_hub.sources[0].state.status == "standby"
