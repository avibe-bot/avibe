"""A partner's next-turn supply, not the chain editor's all-hop status."""

from dataclasses import replace
import threading
from datetime import timedelta
from unittest.mock import Mock

import pytest

from config.v2_config import (
    ModelHubBackendModelConfig,
    ModelHubRouteConfig,
    ModelHubRouteHopConfig,
    ModelHubSourceStateConfig,
)
from core.bots import BotService
from core.handlers.model_hub.rpc import dispatch_model_hub_rpc
from storage.importer import ensure_sqlite_state
from tests.test_model_hub_api import _remote_model_hub_client
from tests.test_model_hub_l3 import NOW, _service, _source
from tests.ui_server_test_helpers import remote_peer
from vibe import model_hub_client, ui_server


MODEL = "shared-model"
EXPIRED = ModelHubSourceStateConfig(status="needs_action", detail_key="models.source.needs_action.oauth_expired")


@pytest.fixture
def bots(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".avibe"))
    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "1")
    ensure_sqlite_state()
    with BotService() as service:
        service.store.ensure_builtin_default_agents([])
        service.ensure_main_bot()
        yield service


def _hub(tmp_path, *sources, model=MODEL):
    service = _service(tmp_path, sources=list(sources))
    agent = service.store.load().agents["vibey"]
    agent.sources.order = [source.id for source in sources]
    agent.models = [ModelHubBackendModelConfig(id=model, origin="provider")]
    return service


async def _read(service):
    return await dispatch_model_hub_rpc(service, "get_bot_supply", {})


@pytest.mark.asyncio
async def test_shared_model_waits_for_first_live_retry_despite_a_manual_blocker(tmp_path, bots, monkeypatch):
    for name in ("writer", "reader", "removed"):
        bots.create_bot(display_name=name, model=MODEL, reasoning_effort="high")
    bots.remove_bot("removed")
    memory = bots.store.create(name="memory", backend="vibey")
    with bots.engine.begin() as conn:
        bots._write_record(conn, memory, {"handle": "memory", "display_name": "Memory"})
    bots.ensure_home(bots.get_bot("memory"))
    later = _source("src_later0001", "Later", status="cooldown", retry_at=(NOW + timedelta(hours=1)).isoformat())
    login = _source("src_login0001", "Login")
    login.state = EXPIRED
    login.base_url = "https://private.example/v1"
    login.masked_credential = "masked-private"
    first = _source("src_first0001", "First")
    hub = _hub(tmp_path, later, login, first)
    hub.recovery.failed(first, "network", model_id=MODEL, generation=1, retry_delays=(12,))
    loop_thread = threading.get_ident()
    load = hub.store.load

    def load_off_loop():
        assert threading.get_ident() != loop_thread
        return load()

    monkeypatch.setattr(hub.store, "load", Mock(side_effect=load_off_loop))
    monkeypatch.setattr(hub, "_unavailable_native_sources", Mock(wraps=hub._unavailable_native_sources))
    main, writer, reader = await _read(hub)
    hub.store.load.assert_called_once_with()
    hub._unavailable_native_sources.assert_called_once()
    assert not hub.recovery.has_pending_state(later.id, MODEL)  # Reading cannot restore a live deadline.
    assert not hub.adapter.invocations
    assert (main["handle"], main["state"], main["reason"]) == ("main", "none", "no_model")
    assert writer == {
        "handle": "writer", "model": MODEL, "reasoning_effort": "high", "state": "waiting",
        "retry_at": (NOW + timedelta(seconds=12)).isoformat(), "reason": "credential_expired",
        "action_source": {"id": login.id, "display_name": "Login"}, "current_source": None, "usual": None,
    }
    assert reader == {**writer, "handle": "reader"}


@pytest.mark.asyncio
async def test_relay_effort_selects_the_wire_hop_and_fallback_is_not_usual(tmp_path, bots):
    family = "gemini-5-nova"
    for effort in ("high", "low"):
        bots.create_bot(display_name=effort, model=family, reasoning_effort=effort)
    primary = _source("src_first0001", "First", protocol="google", vendor="gemini")
    primary.models = [replace(primary.models[0], id=f"{family}-{level}")
                      for level in ("low", "medium", "high", "xhigh")]
    primary.model_states[family + "-high"] = EXPIRED
    fallback = _source("src_other0001", "Second", model_id=family, protocol="google", vendor="gemini")
    hub = _hub(tmp_path, primary, fallback, model=family)
    _, high, low = await _read(hub)
    assert high["state"] == low["state"] == "ok"
    assert high["current_source"] == {"id": fallback.id, "display_name": "Second"}
    assert high["usual"] is False
    assert low["current_source"] == {"id": primary.id, "display_name": "First"}
    assert low["usual"] is True

    # A manual fallback can stay on the same source but use a different target.
    hub.store.load().agents["vibey"].routes[family] = ModelHubRouteConfig(hops=(
        ModelHubRouteHopConfig(primary.id, family),
        ModelHubRouteHopConfig(primary.id, family + "-medium"),
    ))
    _, high, low = await _read(hub)
    assert high["current_source"] == low["current_source"] == {"id": primary.id, "display_name": "First"}
    assert high["usual"] is False and low["usual"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["empty", "fallback", "limit", "restart"])
async def test_cached_relay_reading_changes_only_the_bot_projection(tmp_path, bots, case):
    """A zero reading can stop a Bot before the first failure, without probing or editing its route."""
    from tests.test_model_hub_balance import CAPPED, RELAY, WALLET, _Host, _ref

    bots.create_bot(display_name="writer", model=MODEL)
    relay = _source("src_relay0001", "Relay")
    relay.base_url = RELAY
    other = _source("src_other0001", "Other")
    hub = _hub(tmp_path, relay, other) if case == "fallback" else _hub(tmp_path, relay)
    host = _Host()
    hub.now = lambda: host.now
    cache = tmp_path / "balances.json"
    hub.balance = host.book(cache)
    host.answers[relay.id] = CAPPED if case == "limit" else {**WALLET, "balance": 0}
    await hub.balance.summary([_ref(relay.id)])
    if case == "restart":
        await hub.balance.close()
        hub.balance = host.book(cache)  # The new book has not loaded any readings yet.

    _, row = await _read(hub)
    assert host.asked == [relay.id]
    assert hub.agent_chain("vibey", MODEL)["current"]["source_id"] == relay.id
    if case in {"restart", "fallback"}:
        assert row["state"] == "ok" and row["reason"] is None
        assert row["current_source"]["id"] == (relay.id if case == "restart" else other.id)
        assert row["usual"] is (case == "restart")
    else:
        assert row["reason"] == "balance_exhausted" and row["current_source"] is None
        if case == "limit":
            assert row["state"] == "waiting" and row["retry_at"] == "2026-12-24T14:00:00.123456Z"
            assert row["action_source"] is None
        else:
            assert row["state"] == "interrupted" and row["retry_at"] is None
            assert row["action_source"] == {"id": relay.id, "display_name": "Relay"}
    await hub.balance.close()


@pytest.mark.asyncio
async def test_empty_and_disconnected_routes_are_data_not_errors(tmp_path, bots):
    bots.create_bot(display_name="writer", model=MODEL)
    source = _source("src_first0001", "First")
    source.state = EXPIRED
    hub = _hub(tmp_path, source)
    config = hub.store.load()
    agent = config.agents["vibey"]

    async def status():
        _, row = await _read(hub)
        assert row["current_source"] is None and row["retry_at"] is None
        return row["state"], row["reason"], row["action_source"]

    assert await status() == ("interrupted", "credential_expired", {"id": source.id, "display_name": "First"})
    source.state = ModelHubSourceStateConfig(status="standby")
    hub.recovery.failed(source, "network", model_id=MODEL, generation=1, retry_delays=(0,))
    assert hub.recovery.claim(source, MODEL, generation=2)
    assert await status() == ("waiting", None, None)  # Trial running: no known retry or human action.
    agent.models.clear()
    assert await status() == ("interrupted", "route_unconfigured", None)
    config.sources.clear()
    assert await status() == ("none", "no_source", None)
    config.enabled = False
    assert await status() == ("interrupted", "gateway_off", None)
    agent.mode = "direct"
    assert await status() == ("ok", None, None)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("role", ["member", "viewer"])
def test_read_rights_also_apply_with_hub_off(tmp_path, bots, monkeypatch, role, enabled):
    client, origin = _remote_model_hub_client(tmp_path, role=role)
    bots.create_bot(display_name="writer", model=MODEL)
    hub = _hub(tmp_path, _source("src_first0001", "First"))
    calls = []

    async def post(path, request):
        calls.append(request["operation"])
        return await dispatch_model_hub_rpc(hub, request["operation"], request["payload"])

    monkeypatch.setattr(model_hub_client, "_post", post)
    monkeypatch.setattr(ui_server, "_MODEL_HUB_SERVICE", None)
    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", str(int(enabled)))
    response = client.get("/api/models/bots", base_url=origin, environ_base=remote_peer())
    if role == "viewer":
        assert response.status_code == 403 and not calls
        return
    assert response.status_code == 200
    assert calls == (["get_bot_supply"] if enabled else [])
    _, row = response.get_json()["bots"]
    assert (row["state"], row["reason"]) == (("ok", None) if enabled else ("interrupted", "hub_disabled"))


def test_rpc_error_never_forwards_upstream_details(bots, monkeypatch):
    async def failed(path, request):
        raise model_hub_client.ModelHubError("engine_down", status=503, detail="private", data={"upstream_detail": "private"})

    monkeypatch.setattr(model_hub_client, "_post", failed)
    monkeypatch.setattr(ui_server, "_MODEL_HUB_SERVICE", None)
    response = ui_server.app.test_client().get("/api/models/bots")
    assert response.status_code == 503
    assert set(response.get_json()) == {"ok", "contract_version", "error"}
