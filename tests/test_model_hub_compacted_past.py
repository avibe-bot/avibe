"""A history compacted by one account goes only where it may be readable, and a gap is named, never silent."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import aiohttp
import pytest
from aiohttp import web

from core.handlers.model_hub.adapter import RawOutcomeKind, UpstreamRejection
from core.handlers.model_hub.classification import classify_outcome
from core.handlers.model_hub.opaque_provenance import DEFAULT_MAX_ENTRIES
from core.handlers.model_hub.request import ModelHubRequest
from core.handlers.model_hub.retry import RecoveryRequest
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from tests.test_model_hub_l3 import _canonicalize_fixed_test_routes, _outcome, _service, _source
from tests.test_model_hub_retry_advice import _engine, _invoke as _invoke_client

BLOCK = {"type": "compaction", "id": "cmp_1", "encrypted_content": "gAAAA-of-the-other-account"}
BEFORE = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Three names, please"}]}
AFTER = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "The second one"}]}


def _subscription(source_id="src_chatgpt01"):
    source = _source(source_id, "ChatGPT")
    source.kind, source.billing = "subscription", "monthly"
    return source


def _relay():
    source = _source("src_relay0001", "Relay")
    source.base_url = "https://relay.example.com/v1"
    return source


def _answer(source, refused=False):
    if not refused:
        return _outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source.id)
    return replace(_outcome(RawOutcomeKind.HTTP_ERROR, status=400, source_id=source.id),
                   rejection=UpstreamRejection(status=400, foreign_encrypted_content=refused == "account"))


def _send(service, times=1, block=BLOCK):
    model = _canonicalize_fixed_test_routes(service)["codex"]

    async def scenario():
        gateway = ModelHubTurnGateway(service)
        router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
        statuses = []
        try:
            for turn in range(times):
                launch = await router.resolve("codex", model, process_scope="fixture", turn_id=f"turn-{turn}")
                async with aiohttp.ClientSession() as client, client.post(
                    f"{launch.gateway_base_url}/v1/responses",
                    headers={"Authorization": f"Bearer {launch.gateway_token}",
                             "x-codex-turn-metadata": json.dumps(launch.gateway_request_metadata)},
                    json={"model": launch.runtime_model, "input": [BEFORE, block, AFTER]},
                ) as response:
                    statuses.append(response.status)
        finally:
            await gateway.close()
        return statuses

    return asyncio.run(scenario())


def _invoke(service, model, **extra):
    return service._invoke(
        source=service.store.config.sources[0], model_id="shared-model", stream=False, backend="codex",
        request=ModelHubRequest({"model": model, "input": [BEFORE, BLOCK, AFTER]}, protocol="openai_responses"),
        requested_model_id=model, excluded_source_ids=set(), **extra)


def _sent(service):
    """Per request the item between the two questions: the block, or the line in its place."""
    middles = []
    for request in service.adapter.requests:
        first, middle, last = request["input"]
        assert (first, last) == (BEFORE, AFTER)
        middles.append("block" if middle == BLOCK else (middle["type"], middle["role"], middle["content"][0]["text"]))
    return middles


@pytest.mark.parametrize("kind", ["compaction", "compaction_summary", "context_compaction"])
def test_a_provider_that_cannot_read_it_gets_the_line_in_its_place(tmp_path, kind):
    """MH-CODEX-MOVE-002."""
    relay = _relay()
    service = _service(tmp_path, sources=[relay], outcomes=[_answer(relay)] * 2)
    assert _send(service, times=2, block={**BLOCK, "type": kind}) == [200, 200]
    line, again = _sent(service)
    # The same words at the same place each time, so the provider's cache holds.
    assert line == again != "block" and line[:2] == ("message", "developer")


def test_a_chatgpt_subscription_gets_the_block_and_keeps_it_while_it_answers(tmp_path):
    source = _subscription()
    service = _service(tmp_path, sources=[source], outcomes=[_answer(source)] * 2)
    assert _send(service, times=2) == [200, 200]
    assert _sent(service) == ["block", "block"]


def test_openais_own_key_is_asked_too(tmp_path):
    source = _source("src_official1", "OpenAI")
    service = _service(tmp_path, sources=[source], outcomes=[_answer(source)])
    assert _send(service) == [200]
    assert _sent(service) == ["block"]


def test_two_chats_refused_at_once_are_both_answered(tmp_path):
    """Two copies of one chat carry the same block; the first refusal must not use up the other's second try."""
    source = _subscription()
    service = _service(tmp_path, sources=[source], outcomes=[_answer(source, "account")] * 2 + [_answer(source)] * 2)
    invoke, both = service.adapter.invoke, asyncio.Event()

    async def together(*args, **kwargs):
        handle = await invoke(*args, **kwargs)
        if len(service.adapter.requests) >= 2:
            both.set()
        await both.wait()
        return handle

    service.adapter.invoke = together
    model = _canonicalize_fixed_test_routes(service)["codex"]

    async def scenario():
        return await asyncio.wait_for(asyncio.gather(_invoke(service, model), _invoke(service, model)), 10)

    assert [outcome.http_status for _handle, outcome, _cancelled in asyncio.run(scenario())] == [200, 200]
    assert [middle == "block" for middle in _sent(service)] == [True, True, False, False]


def test_an_exact_resend_is_never_sent_changed(tmp_path):
    """It must be the same body again. Its refusal is said as it is, and the next message is answered."""
    source = _subscription()
    service = _service(tmp_path, sources=[source], outcomes=[_answer(source, "account")])
    model = _canonicalize_fixed_test_routes(service)["codex"]
    resend = RecoveryRequest(service.recovery)
    resend.resending = True
    _handle, outcome, _cancelled = asyncio.run(_invoke(service, model, recovery_request=resend))
    assert outcome.http_status == 400 and _sent(service) == ["block"]


def test_a_relay_that_refuses_with_the_same_code_is_not_asked_twice(tmp_path):
    relay = _relay()
    service = _service(tmp_path, sources=[relay], outcomes=[_answer(relay, "account")])
    assert _send(service)[0] == 400 and len(service.adapter.requests) == 1


def test_the_refused_history_itself_is_kept_nowhere(tmp_path):
    source = _subscription()
    service = _service(tmp_path, sources=[source], outcomes=[_answer(source, "account"), _answer(source)])
    assert _send(service) == [200]
    kept = service.refused_pasts._records
    assert len(kept) == 1 and BLOCK["encrypted_content"] not in repr(kept)
    assert service.refused_pasts.max_entries == DEFAULT_MAX_ENTRIES
    assert not any(BLOCK["encrypted_content"] in repr(value) for name, value in vars(service).items() if name != "adapter")


def test_another_accounts_block_is_refused_once_and_never_sent_again(tmp_path):
    source = _subscription()
    service = _service(tmp_path, sources=[source], outcomes=[_answer(source, "account"), _answer(source), _answer(source)])
    assert _send(service, times=2) == [200, 200]
    first, *rest = _sent(service)
    assert first == "block" and len(rest) == 2 and "block" not in rest
    assert service.store.config.sources[0].state_for("shared-model").status == "standby"


@pytest.mark.parametrize("answers, requests", [(["other"], 1), (["account", "account"], 2)])
def test_any_other_refusal_is_an_ordinary_error_and_nothing_is_tried_a_third_time(tmp_path, answers, requests):
    source = _subscription()
    service = _service(tmp_path, sources=[source], outcomes=[_answer(source, answer) for answer in answers])
    assert _send(service)[0] == 400
    assert len(service.adapter.requests) == requests


def test_a_fall_over_inside_the_hub_from_the_account_that_wrote_it_names_the_gap(tmp_path):
    first, relay = _subscription(), _relay()
    service = _service(tmp_path, sources=[first, relay], outcomes=[
        _outcome(RawOutcomeKind.HTTP_ERROR, status=503, source_id=first.id), _answer(relay)])
    assert _send(service) == [200]
    to_chatgpt, to_relay = _sent(service)
    assert to_chatgpt == "block" and to_relay != "block"


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streaming"])
@pytest.mark.parametrize("error_type", ["invalid_request_error", None])
@pytest.mark.parametrize("code, foreign", [
    ("invalid_encrypted_content", True), ("thinking_signature_invalid", True), ("invalid_value", False), (None, False)])
def test_the_providers_own_code_survives_the_wire_and_is_what_counts(stream, error_type, code, foreign):
    """openai/codex#13724, through the real client: its observation lets only listed codes pass."""
    error = {"type": error_type, "code": code, "param": None, "message": (
        "Encrypted content organization_id did not match the target organization. invalid_encrypted_content")}

    async def respond(_request):
        return web.json_response({"error": {key: value for key, value in error.items() if value}}, status=400)

    async def scenario():
        async with _engine(respond) as (client, _requests):
            return (await _invoke_client(client, "openai_responses", stream))[0]

    outcome = asyncio.run(scenario())
    assert outcome.rejection.foreign_encrypted_content is foreign
    # A fact for the one resend. The Source is not to blame, and the request is refused as before.
    assert classify_outcome(outcome).action == "surface"
