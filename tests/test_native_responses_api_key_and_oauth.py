"""Native Responses admission and full-history handback through the real Turn gateway."""

from contextlib import aclosing
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
import yaml

from core.agent_core.ai import responses_native
from core.agent_core.ai.openai_responses import OpenAIResponsesAdapter
from core.agent_core.ai.provider import Done, ProviderError, TextDelta, ThreadObservation
from core.agent_core.messages import AssistantMessage, Origin, TextBlock, UserMessage
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.native_refusal import NativeRefusal
from modules.agents.base import AgentRequest
from modules.agents.model_hub import launch_for_context
from modules.agents.vibey.agent import VibeyAgent, _Run
from tests.agent_core.ai.test_provider_adapters import _events, _request
from tests.test_model_hub_l3 import LiveInvokeHandle, _outcome
from tests.test_native_responses_gateway import MODEL, accept, claim, fixture_hub, resolved_launch, settle
from tests.test_vibey_agent import _Controller, engine  # noqa: F401
from vibe.model_hub_runtime import native_responses_wire
from vibe.model_hub_runtime.config import render_engine_config
from vibe.model_hub_runtime.native_responses_projection import eligible_source

pytestmark = pytest.mark.asyncio


def _bind_subscription(hub):
    """Keep the fixture's primary API key as a positive control for the same model."""
    store = hub.supervisor.state_store
    config = hub.service.store.load()
    _, source = config.sources
    source.kind, source.vendor, source.billing = "subscription", "codex", "monthly"
    source.credential_ref = store.bind_oauth_credential(source.id, source.vendor, "codex-fixture.json")
    return store.sync_sources(hub.service._bindings(config))


def _prefer(hub, source_id):
    route = hub.service.store.load().agents["vibey"].routes["menu-alias"]
    route.hops = tuple(sorted(route.hops, key=lambda hop: hop.source_id != source_id))


def _record_http(hub, monkeypatch):
    calls = []

    async def ordinary(source_id, model_id, request, stream, origin, *, on_admitted=None):
        calls.append((source_id, dict(request)))
        if on_admitted:
            on_admitted()
        return LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source_id), (
            b'data: {"type":"response.output_item.added","output_index":0,"item":{"type":"message","id":"msg"}}\n\n',
            b'data: {"type":"response.output_text.delta","output_index":0,"delta":"HTTP answer"}\n\n',
            b'data: {"type":"response.completed","response":{"id":"resp_http","status":"completed",'
            b'"output":[{"type":"message","content":[{"type":"output_text","text":"HTTP answer"}]}],'
            b'"usage":{"input_tokens":2,"output_tokens":2}}}\n\n',
        ))

    monkeypatch.setattr(hub.service.adapter, "invoke", ordinary)
    return calls


def _user(text):
    return UserMessage((TextBlock(text),))


def _assert_full(body, texts):
    assert "previous_response_id" not in body and "conversation" not in body
    assert [item["role"] for item in body["input"]] == ["user", "assistant"] * (len(texts) // 2) + ["user"]
    assert [item["content"][0]["text"] for item in body["input"]] == texts


async def _turn(db, hub, session, turn, messages, answer):
    context = claim(db, session, turn)
    req = AgentRequest(context, turn, turn, ".", session, session, session,
                       vibe_agent_backend="vibey", vibe_agent_model="menu-alias")
    # Preflight carries the refusal separately from the hop's portable fields.
    controller = _Controller(db, context.platform)
    controller.model_hub_runtime = hub.controller.model_hub_runtime
    agent = VibeyAgent(controller, engine=db, providers=lambda _: OpenAIResponsesAdapter(gateway=True))
    observation = ThreadObservation(session)
    async with aclosing(await agent._preflight(_Run(req, session, turn, "test"))) as router:
        launch = launch_for_context(context)
        accept(db, turn)
        endpoint = (await router.resolve()).endpoint
        request = replace(_request("openai_responses", messages=messages), endpoint=endpoint, thread_observation=observation)
        events = await _events(router.provider_for(endpoint.protocol), request)
    assert not any(isinstance(e, ProviderError) for e in events), events
    assert "".join(e.delta for e in events if isinstance(e, TextDelta)) == answer
    assert isinstance(events[-1], Done)
    message = events[-1].message
    assert message.error_message is None and message.content == (TextBlock(answer),)
    await settle(db, hub.controller.model_hub_runtime, turn)
    return launch, observation.attempts, message


async def test_subscription_with_marker_on_silently_uses_full_http(engine, tmp_path, monkeypatch):
    async with fixture_hub(tmp_path, monkeypatch, with_alternate=True) as hub:
        key, oauth = _bind_subscription(hub)
        _prefer(hub, oauth.source_id)
        supervisor = hub.supervisor
        store = supervisor.state_store
        assert supervisor.native_responses_enabled and eligible_source(oauth)
        assert supervisor.native_route(oauth.source_id, MODEL) is None
        instance, secrets = store.prepare_instance("fixture")
        config = render_engine_config(
            instance / "config.yaml", host="127.0.0.1", port=18231, auth_dir=store.auth_dir,
            runtime_secrets=secrets, sources=[key, oauth], state_store=store, native_responses=True,
        )
        entry, = yaml.safe_load(config)["codex-api-key"]
        assert entry["prefix"] == key.prefix and entry["websockets"] is True
        dial = AsyncMock(wraps=native_responses_wire.dial)
        monkeypatch.setattr(native_responses_wire, "dial", dial)
        calls = _record_http(hub, monkeypatch)
        history = ()
        for turn, text in (("turn_one", "first"), ("turn_two", "next")):
            history += (_user(text),)
            launch, attempts, reply = await _turn(engine, hub, "ses_oauth", turn, history, "HTTP answer")
            assert launch.source_id == oauth.source_id and launch.native_responses_grant is None
            assert launch.native_responses_refusal is NativeRefusal.PROJECTION
            attempt, = attempts
            assert (attempt["mode"], attempt["reason"]) == ("direct_full", "no_admission")
            assert attempt["admission_refusal"] == "engine_route_unavailable"
            history += (reply,)
        dial.assert_not_called()
        assert not hub.sockets and not hub.frames
        assert [source for source, _ in calls] == [oauth.source_id, oauth.source_id]
        _assert_full(calls[0][1], ["first"])
        _assert_full(calls[1][1], ["first", "HTTP answer", "next"])


async def test_gateway_refuses_subscription_even_with_an_injected_native_route(engine, tmp_path, monkeypatch):
    async with fixture_hub(tmp_path, monkeypatch, with_alternate=True) as hub:
        key, oauth = _bind_subscription(hub)
        _prefer(hub, oauth.source_id)
        # Bypass only the supervisor's projection check, keeping a current launch and matching credential.
        route = replace(hub.supervisor.native_route(key.source_id, MODEL), source=oauth.source_id,
                        credential_ref=oauth.credential_ref, prefix=oauth.prefix)
        monkeypatch.setattr(hub.supervisor, "native_route", lambda source, model: route)
        launch = await resolved_launch(hub, claim(engine, "ses_kind", "turn_kind"))
        assert launch.source_id == oauth.source_id and launch.native_responses_grant is None
        assert launch.native_responses_refusal is NativeRefusal.KIND
        assert launch.native_responses_refusal.value == "not_api_key"
        assert not hub.gateway._native.launches


async def test_api_key_after_subscription_starts_without_the_old_parent(engine, tmp_path, monkeypatch, request):
    session = "ses_mixed"
    request.addfinalizer(lambda: responses_native.forget(session))
    async with fixture_hub(tmp_path, monkeypatch, with_alternate=True, mode="consumer") as hub:
        key, oauth = _bind_subscription(hub)
        calls = _record_http(hub, monkeypatch)
        history = (_user("remember violet"),)
        first, attempts, seed = await _turn(engine, hub, session, "turn_seed", history, "violet")
        assert first.source_id == key.source_id and attempts[0]["outcome"] == "committed"
        assert hub.gateway._native.pool._entries[session].committed.response == "resp_1"

        _prefer(hub, oauth.source_id)
        history += (seed, _user("which color?"))
        second, _, reply = await _turn(engine, hub, session, "turn_http", history, "HTTP answer")
        assert second.source_id == oauth.source_id and second.native_responses_grant is None
        assert not hub.gateway._native.pool._entries
        (source, body), = calls
        assert source == oauth.source_id
        _assert_full(body, ["remember violet", "violet", "which color?"])

        _prefer(hub, key.source_id)
        history += (reply, _user("again?"))
        third, attempts, _ = await _turn(engine, hub, session, "turn_fresh", history, "violet")
        assert third.source_id == key.source_id and third.native_responses_grant
        attempt, = attempts
        assert (attempt["mode"], attempt["reason"], attempt["outcome"]) == ("create", "no_parent", "committed")
        assert len(hub.sockets) == len(hub.frames) == 2 and len(calls) == 1
        _assert_full(hub.frames[1], ["remember violet", "violet", "which color?", "HTTP answer", "again?"])


async def test_not_sent_handback_stays_on_healthy_primary_with_two_api_keys(engine, tmp_path, monkeypatch):
    async with fixture_hub(tmp_path, monkeypatch, with_alternate=True, mode="reject") as hub:
        plan = hub.service._invocation_resolution(hub.service.store.load(), "vibey", "menu-alias", "hub")
        assert [hop.source_id for hop in plan.candidate_hops] == ["src_native001", "src_ordinary002"]
        calls = _record_http(hub, monkeypatch)
        history = (
            _user("first"),
            AssistantMessage((TextBlock("earlier answer"),), Origin("openai", "openai_responses", MODEL), "stop"),
            _user("next"),
        )
        launch, attempts, _ = await _turn(engine, hub, "ses_primary", "turn_reject", history, "HTTP answer")
        assert launch.source_id == "src_native001" and launch.native_responses_grant
        native, ordinary = attempts
        assert (native["mode"], native["outcome"]) == ("create", "not_sent")
        assert (ordinary["mode"], ordinary["reason"]) == ("direct_full", "not_sent")
        assert len(hub.sockets) == len(hub.frames) == 1
        (source, body), = calls
        assert source == launch.source_id
        _assert_full(body, ["first", "earlier answer", "next"])
