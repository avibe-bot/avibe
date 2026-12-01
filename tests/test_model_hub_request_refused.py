"""A provider refusing a request is not evidence that its Source is broken."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from config.v2_config import ModelHubSourceStateConfig
from core.backend_failure import emit_backend_failure
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.classification import classify_outcome
from core.handlers.model_hub.request import ModelHubRequest
from core.handlers.model_hub.service import ModelHubError, _binding
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from core.run_settlement import SETTLED_BY_TERMINAL_RESULT
from modules.agents.model_hub import ModelHubRuntimeRouter
from modules.im import MessageContext
from tests.test_model_hub_l3 import _outcome, _source
from tests.test_model_hub_transport_leases import LeaseSupervisor
from tests.test_model_hub_vibey_consumer import _validate, _vibey_service
from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
from vibe.model_hub_runtime.client import _raw_error_fields
from vibe.model_hub_runtime.state import EngineStateStore


@pytest.mark.parametrize("case", ["one", "handoff", "both", "legacy"])
async def test_recorded_messages_refusal_and_saved_source_test(tmp_path, case):
    """Real Messages HTTP on both sides of Avibe, not a preclassified adapter result.

    A handoff never pretends the first grant was revoked. A single Source's refusal
    must reach the turn notice, and only a fresh successful Test may repair an old mark.
    """
    first = _source("src_primary01", "Subscription", vendor="anthropic", protocol="anthropic")
    first.kind, first.billing = "subscription", "monthly"
    sources = [first]
    if case in {"both", "handoff"}:
        sources.append(_source("src_second001", "Backup", vendor="anthropic", protocol="anthropic"))
    state = EngineStateStore(tmp_path / "engine")
    first.credential_ref = state.bind_oauth_credential(first.id, "anthropic", "fixture.json")
    for source in sources[1:]:
        source.credential_ref = state.store_api_key("fixture", vendor=source.vendor, protocol=source.protocol)
    state.sync_sources([_binding(s) for s in sources])
    models = [f"{state.get_source(s.id).prefix}/{s.models[0].id}" for s in sources]
    requests = []

    async def messages(request):
        model = (await request.json())["model"]
        requests.append(model)
        if case != "legacy" and (model == models[0] or case == "both"):
            return web.Response(
                status=403,
                content_type="application/json",
                body=b'{"error":{"type":"forbidden","message":"Request not allowed"}}',
            )
        return web.json_response(
            {
                "type": "message",
                "content": [{"type": "text", "text": "pong"}],
                "usage": {"input_tokens": 2, "output_tokens": 1},
            }
        )

    app = web.Application()
    app.router.add_post("/v1/messages", messages)
    server = TestServer(app)
    await server.start_server()
    service = _vibey_service(tmp_path, sources)
    service.recovery.window_seconds = 120
    adapter = CLIProxyEngineAdapter(supervisor=LeaseSupervisor(str(server.make_url("")).rstrip("/")), state_store=state)
    service.adapter.invoke = adapter.invoke
    if case == "legacy":
        first.state = ModelHubSourceStateConfig(
            status="needs_action", detail_key="models.source.needs_action.credential_revoked"
        )
        for _ in range(2):
            result = await service.probe_source(first.id, {"model": first.models[0].id})
            assert result["reachable"]
            assert service.store.load().sources[0].state.status == "standby"
            assert service.store.load().sources[0].credential_ref == first.credential_ref
        assert requests == [models[0], models[0]]
        assert [(e["kind"], e["to_source"]) for e in service.events.list()] == [("recover", first.id)]
        requests.clear()
    else:
        probe = await service.probe_source(first.id, {"model": first.models[0].id})
        assert probe["error"] == "models.probe.request_refused"
        assert requests == [models[0]]
        requests.clear()

    language = "zh" if case == "both" else "en"
    gateway = ModelHubTurnGateway(service, language_provider=lambda: language)
    router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
    try:
        hop = await router.resolve_hop("menu-alias", process_scope="fixture", turn_id="turn-refused")
        async with aiohttp.ClientSession(trust_env=False) as client:
            async with client.post(
                f"{hop['base_url']}/messages",
                headers={
                    "Authorization": f"Bearer {hop['token']}",
                    **hop["request_headers"],
                },
                json={
                    "model": hop["runtime_model"],
                    "messages": [{"role": "user", "content": "ping"}],
                    "stream": False,
                },
            ) as response:
                body = await response.json()
                if case in {"handoff", "legacy"}:
                    assert response.status == 200 and body["content"][0]["text"] == "pong"
                else:
                    expected = (
                        "Subscription、Backup 拒绝了这次请求。可以重试，或换一个模型。"
                        if case == "both"
                        else "Subscription refused this request. Try again, or choose another model."
                    )
                    assert response.status == 400 and body["error"]["code"] == "request_refused"
                    assert body["error"]["message"] == expected
                    # Vibey supplies its own fallback copy, but the trusted, exact-turn Hub projection wins.
                    context = MessageContext(
                        user_id="user",
                        channel_id="channel",
                        platform="avibe",
                        platform_specific={"turn_token": "turn-refused"},
                    )
                    controller = SimpleNamespace(
                        config=SimpleNamespace(language=language),
                        model_hub_turn_gateway=gateway,
                        emit_agent_message=AsyncMock(return_value="notice"),
                    )
                    await emit_backend_failure(
                        controller, context, "vibey", "native error", display_text="invalid request"
                    )
                    assert controller.emit_agent_message.await_args_list[0].args[2] == expected
        assert requests == models
        assert all(s.state.status == "standby" for s in service.store.load().sources)
        assert not service.recovery_annotations(service.store.load())
        events = service.events.list()
        if case == "handoff":
            assert [(e["kind"], e["reason"]) for e in events] == [("switch", "request_refused")]
            _validate("resolution-event.schema.json", events[0])
        elif case in {"one", "both"}:
            assert events == []
        gateway.correlation.settle("turn-refused", settled_by=SETTLED_BY_TERMINAL_RESULT)
        record = service.provenance.get("turn-refused")
        assert record["outcome"] == ("served" if case in {"handoff", "legacy"} else "exhausted")
        assert [a["reason"] for a in record["failed_attempts"]] == ["request_refused"] * {
            "handoff": 1,
            "both": 2,
            "one": 1,
            "legacy": 0,
        }[case]
        _validate("turn-provenance.schema.json", record)
    finally:
        await gateway.close()
        await server.close()


@pytest.mark.parametrize("with_stream_skip", [False, True])
@pytest.mark.parametrize("ban_first", [False, True])
async def test_mixed_exhaustion_keeps_the_real_blocker_but_next_turn_can_use_the_refusing_source(tmp_path, ban_first, with_stream_skip):
    sources = [_source("src_primary01", "Google", vendor="custom", protocol="google"),
               _source("src_backup001", "Anthropic", vendor="anthropic", protocol="anthropic")]
    denied, banned = (sources[1], sources[0]) if ban_first else sources
    if with_stream_skip:
        # The route lists this hop, but CPA cannot convert its Responses stream to Google.
        # It must not turn an interrupted request into an imaginary wait at exhaustion.
        sources.append(_source("src_responses1", "Responses", protocol="openai_responses"))
    service = _vibey_service(tmp_path, sources)
    service.adapter.outcomes.extend([
        _outcome(RawOutcomeKind.HTTP_ERROR, source_id=s.id, status=403, code="account_banned" if s == banned else None)
        for s in sources[:2]
    ])
    with pytest.raises(ModelHubError) as failure:
        await service.resolve(backend="vibey", model_id="menu-alias", request=ModelHubRequest({}, protocol="google"),
                              stream=with_stream_skip)
    assert [call[0] for call in service.adapter.invocations] == [s.id for s in sources[:2]]
    assert (failure.value.status, failure.value.supply_state) == (400, "interrupted")
    facts = failure.value.turn_outcome.supply_facts
    assert not facts.retry_at
    assert [(b.source_id, b.reason) for b in facts.blockers] == [(banned.id, "account_banned")]
    assert service.agent_chain("vibey", "menu-alias")["current"]["source_id"] == denied.id


@pytest.mark.parametrize(
    "code, reason",
    [
        ("api_key_revoked", "credential_revoked"),
        ("refresh_token_revoked", "credential_revoked"),
        ("token_revoked", "credential_revoked"),
        ("account_disabled", "account_banned"),
        ("billing_error", "balance_exhausted"),
        ("not_account_banned", "request_refused"),
        ("maybe_token_revoked", "request_refused"),
        (None, "request_refused"),
    ],
)
def test_403_is_not_source_evidence_without_a_closed_code(code, reason):
    raw_type, raw_code, candidates = _raw_error_fields(
        json.dumps(
            {
                "error": {"type": "forbidden", "code": code, "message": "token_revoked"},
                "metadata": {"code": "api_key_revoked"},
            }
        ).encode()
    )
    outcome = replace(
        _outcome(RawOutcomeKind.HTTP_ERROR, status=403, code=raw_code),
        error_type=raw_type,
        error_candidates=candidates,
        upstream_detail="token_revoked",
    )
    assert classify_outcome(outcome).reason == reason
    streamed = classify_outcome(replace(outcome, stream_started=True))
    assert (streamed.action, streamed.reason, streamed.error_code) == ("surface", reason, "stream_interrupted")
