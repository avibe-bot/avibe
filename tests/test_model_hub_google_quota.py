"""A Google 429 that names a used-up quota rests its Source until Google's own reset, from the answer's bytes on."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

from aiohttp import web
import pytest

from config.v2_config import ModelHubBackendModelConfig, ModelHubModelConfig, ModelHubRouteConfig, ModelHubRouteHopConfig
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.classification import classify_outcome
from core.handlers.model_hub.request import ModelHubRequest
from core.handlers.model_hub.retry import RECOVERY_EXHAUSTED_CODE, quota_reset_evidence
from core.handlers.model_hub.service import ModelHubError
from tests.test_model_hub_google import GOOGLE_RESPONSE, _sse
from tests.test_model_hub_google_first_byte_fallback import MODEL, _google_source
from tests.test_model_hub_retry_advice import _engine, _invoke
from tests.test_model_hub_retry_lifecycle import loopback_engine
from tests.test_model_hub_retry_policy import Clock
from tests.test_model_hub_vibey_consumer import _vibey_service

RPC = "type.googleapis.com/google.rpc."
MESSAGE = "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 2h26m5s."
USED_UP = {"@type": RPC + "ErrorInfo", "reason": "QUOTA_EXHAUSTED", "domain": "cloudcode-pa.googleapis.com"}


def _error(*details, code=429, message=MESSAGE):
    error = {"code": code, "message": message, "status": "RESOURCE_EXHAUSTED"}
    if details:
        error["details"] = list(details)
    return {"error": error}


def _info(reason, **metadata):
    return {**USED_UP, "reason": reason, **({"metadata": metadata} if metadata else {})}


def _retry(delay):
    return {"@type": RPC + "RetryInfo", "retryDelay": delay}


# (body, reason, seconds from the answer to the reset it proves)
ANSWERS = {
    "retry_info": (_error(USED_UP, _retry("8765s")), "quota_exhausted", 8765),
    "retry_info_first": (_error(_retry("8765s"), USED_UP), "quota_exhausted", 8765),
    "fraction_rounds_up": (_error(USED_UP, _retry("8764.2s")), "quota_exhausted", 8765),
    "metadata_delay": (_error(_info("QUOTA_EXHAUSTED", quotaResetDelay="2h26m5s")), "quota_exhausted", 8765),
    "metadata_delay_with_fraction": (
        _error(_info("QUOTA_EXHAUSTED", quotaResetDelay="134h7m35.5s")), "quota_exhausted", 482856,
    ),
    "retry_info_wins": (
        _error(_info("QUOTA_EXHAUSTED", quotaResetDelay="1h"), _retry("8765s")), "quota_exhausted", 8765,
    ),
    "zero_falls_to_metadata": (
        _error(_info("QUOTA_EXHAUSTED", quotaResetDelay="1h"), _retry("0s")), "quota_exhausted", 3600,
    ),
    "endpoint": (_error(_info("QUOTA_ENDPOINT_EXHAUSTED"), _retry("60s")), "quota_exhausted", 60),
    "product": (_error(_info("QUOTA_PRODUCT_EXHAUSTED"), _retry("60s")), "quota_exhausted", 60),
    "recipe": (_error(_info("QUOTA_RECIPE_EXHAUSTED"), _retry("60s")), "quota_exhausted", 60),
    "no_time": (_error(USED_UP), "quota_exhausted", None),
    "zero": (_error(USED_UP, _retry("0s")), "quota_exhausted", None),
    "negative": (_error(USED_UP, _retry("-5s")), "quota_exhausted", None),
    "odd": (_error(USED_UP, _retry("tomorrow")), "quota_exhausted", None),
    "not_a_string": (_error(USED_UP, _retry({"seconds": 60})), "quota_exhausted", None),
    "past_the_window": (_error(USED_UP, _retry("604800000s")), "quota_exhausted", None),
    "past_the_window_falls_to_metadata": (
        _error(_info("QUOTA_EXHAUSTED", quotaResetDelay="2h"), _retry("604800000s")), "quota_exhausted", 7200,
    ),
    "huge": (_error(USED_UP, _retry("9" * 400 + "s")), "quota_exhausted", None),
    "capacity": (_error(_info("MODEL_CAPACITY_EXHAUSTED"), _retry("8765s")), "rate_limited", None),
    "rate_limit": (_error(_info("RATE_LIMIT_EXCEEDED"), _retry("8765s")), "rate_limited", None),
    "unknown_reason": (_error(_info("SOMETHING_NEW"), _retry("8765s")), "rate_limited", None),
    "two_reasons": (_error(USED_UP, _info("RATE_LIMIT_EXCEEDED"), _retry("8765s")), "rate_limited", None),
    "reason_of_another_type": (
        _error({"@type": RPC + "Help", "reason": "QUOTA_EXHAUSTED"}, _retry("8765s")), "rate_limited", None,
    ),
    "more_details_than_are_kept": (
        _error(USED_UP, _retry("8765s"), *[{"@type": RPC + "Help"}] * 60, _info("RATE_LIMIT_EXCEEDED")),
        "rate_limited", None,
    ),
    "star_key": ({"error": {**_error()["error"], "details": {"*": USED_UP}}}, "rate_limited", None),
    # What an AI Studio key past its free quota answers: no ErrorInfo, some seconds of RetryInfo.
    "studio_key": (_error({"@type": RPC + "QuotaFailure", "violations": []}, _retry("34s")), "rate_limited", None),
    "message_only": (_error(), "rate_limited", None),
    "details_not_a_list": ({"error": {**_error()["error"], "details": {"reason": "QUOTA_EXHAUSTED"}}}, "rate_limited", None),
}
ROADS = ("google", "openai_chat", "openai_responses")


def _verdict(outcome):
    decision = classify_outcome(outcome)
    reset = quota_reset_evidence(decision, outcome)
    return decision.reason, reset and round((reset - outcome.response_received_at).total_seconds())


@pytest.mark.parametrize("case", ANSWERS)
@pytest.mark.parametrize("protocol", ROADS)
@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streaming"])
async def test_a_google_429_is_used_up_only_by_its_reason_and_keeps_its_reset(protocol, stream, case):
    body, reason, reset = ANSWERS[case]

    async def respond(_request):
        return web.json_response(body, status=429)

    async with _engine(respond) as (client, requests):
        outcome, _ = await _invoke(client, protocol, stream)

    assert (outcome.kind, outcome.http_status) == (RawOutcomeKind.HTTP_ERROR, 429)
    assert _verdict(outcome) == (reason, reset)
    # No advice from the body but the reset it proves.
    assert outcome.retry_after == (str(reset) if reset else None)
    assert len(requests) == 1


@pytest.mark.parametrize("body", [
    b"", b"not json", b'{"error":', json.dumps(ANSWERS["retry_info"][0]).encode()[:-1],
], ids=["empty", "text", "cut", "one_byte_short"])
@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streaming"])
async def test_a_429_that_cannot_be_read_is_the_ordinary_rate_limit(stream, body):
    async def respond(_request):
        return web.Response(status=429, body=body, content_type="application/json")

    async with _engine(respond) as (client, _requests):
        outcome, _ = await _invoke(client, "google", stream)
    assert _verdict(outcome) == ("rate_limited", None)


async def test_only_a_429_can_be_used_up():
    async def respond(_request):
        return web.json_response(_error(USED_UP, _retry("8765s"), code=503), status=503)

    async with _engine(respond) as (client, _requests):
        outcome, _ = await _invoke(client, "google", False)
    assert _verdict(outcome) == ("server_error", None)
    assert outcome.quota_reset_advice is None


BREAKS = {
    "google": (_sse({"candidates": [{"content": {"role": "model", "parts": [{"text": "half"}]}}]}), _sse),
    "openai_chat": (_sse({"choices": [{"delta": {"content": "half"}}]}), _sse),
    # CPA nests the upstream's own envelope in its Responses failure events.
    "openai_responses": (
        b"event: response.output_text.delta\n" + _sse({"type": "response.output_text.delta", "delta": "half"}),
        lambda body: b"event: response.failed\n" + _sse({"type": "response.failed", "response": body}),
    ),
}


@pytest.mark.parametrize("after_output", [False, True])
@pytest.mark.parametrize("protocol", ROADS)
@pytest.mark.parametrize("case", ["retry_info", "metadata_delay", "zero", "rate_limit", "message_only"])
async def test_a_stream_that_breaks_with_the_429_keeps_its_reason_and_reset(protocol, case, after_output):
    body, reason, reset = ANSWERS[case]
    output, frame = BREAKS[protocol]

    async def respond(_request):
        return web.Response(body=(output if after_output else b"") + frame(body), content_type="text/event-stream")

    async with _engine(respond) as (client, _requests):
        outcome, _ = await _invoke(client, protocol, True)
    if reason == "rate_limited" and protocol != "google":
        reason = "unclassified_error"  # As before: only Google's own stream reads a bare number for a code.
    assert (outcome.http_status, outcome.stream_started) == (200, after_output)
    assert _verdict(outcome) == (reason, reset)


async def test_a_stream_reset_counts_from_the_frame_that_named_it():
    body, _reason, reset = ANSWERS["retry_info"]
    output, frame = BREAKS["google"]
    named = []

    async def respond(request):
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(output + frame(body))
        named.append(datetime.now(timezone.utc))
        await asyncio.sleep(1.5)  # The connection lingers behind its error.
        return response

    async with _engine(respond) as (client, _requests):
        outcome, _ = await _invoke(client, "google", True)
    assert _verdict(outcome) == ("quota_exhausted", reset)
    assert abs((outcome.response_received_at - named[0]).total_seconds()) < 1


@pytest.mark.parametrize("root, nested, used_up, reset", [
    (_error(USED_UP, _retry("8765s")), _error(_info("RATE_LIMIT_EXCEEDED")), False, None),
    ({"error": {"code": 429, "message": MESSAGE}}, _error(USED_UP, _retry("8765s"), code=503), False, None),
    (_error(_info("QUOTA_EXHAUSTED", quotaResetDelay="2h")), _error(_retry("8765s"), code=503), True, 7200),
], ids=["reasons_disagree", "reason_beside_the_429", "delay_beside_the_429"])
async def test_the_429_its_reason_and_its_reset_come_from_one_envelope(root, nested, used_up, reset):
    async def respond(_request):
        event = {"type": "error", **root["error"], "error": nested["error"]}
        return web.Response(body=b"event: error\n" + _sse(event), content_type="text/event-stream")

    async with _engine(respond) as (client, _requests):
        outcome, _ = await _invoke(client, "openai_responses", True)
    reason, seconds = _verdict(outcome)
    assert (reason == "quota_exhausted", seconds) == (used_up, reset)


def _road(tmp_path, monkeypatch, sources):
    """The real service, resolver and client over a loopback engine, all on one clock."""
    service, clock = _vibey_service(tmp_path, sources), Clock()
    service.now, service.recovery = clock.now, clock.policy()

    class ReceiptClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now()

    monkeypatch.setattr("vibe.model_hub_runtime.client.datetime", ReceiptClock)
    return service, clock


async def _ask(service, model="menu-alias"):
    resolved = await service.resolve_with_recovery(
        backend="vibey", model_id=model, request={"contents": []}, supply_channel="hub",
    )
    await resolved.handle.close_stream()
    return resolved.source_id


def _google(calls, used_up):
    async def respond(request):
        path = request.path
        calls.append(path)
        if any(part in path for part in used_up):
            return web.json_response(ANSWERS["retry_info"][0], status=429)
        return web.json_response(GOOGLE_RESPONSE)

    return respond


async def test_a_used_up_subscription_is_left_alone_until_its_reset(tmp_path, monkeypatch):
    """MH-RETRY-ADVICE-005: the chat goes on over the second Source; the first is asked again at Google's time."""
    first, second = _google_source("src_first0001"), _google_source("src_second001", kind="api_key")
    # The subscription also serves Claude models, from a quota of their own.
    first.models.append(ModelHubModelConfig(id="claude-opus-5-5-high", provenance="discovered"))
    service, clock = _road(tmp_path, monkeypatch, [first, second])
    vibey = service.store.config.agents["vibey"]
    vibey.models.append(ModelHubBackendModelConfig(id="claude-alias"))
    vibey.routes["claude-alias"] = ModelHubRouteConfig((ModelHubRouteHopConfig(first.id, "claude-opus-5-5-high"),))
    calls, used_up = [], []
    async with loopback_engine(tmp_path, service, _google(calls, used_up)):
        prefix = next(
            binding.prefix for binding in service.adapter.state_store.list_sources() if binding.source_id == first.id
        )
        gemini = f"{prefix}/{MODEL}"
        used_up.append(gemini)

        assert await _ask(service) == second.id
        assert sum(gemini in path for path in calls) == 1
        state = service.store.load().sources[0].state_for(MODEL)
        assert (state.status, state.detail_key) == ("cooldown", "models.source.cooldown.quota_exhausted")
        assert state.retry_at == (clock.now() + timedelta(seconds=8765)).isoformat()

        assert await _ask(service, "claude-alias") == first.id
        clock.advance(8764)
        assert await _ask(service) == second.id
        assert sum(gemini in path for path in calls) == 1

        used_up.clear()
        clock.advance(1)
        assert await _ask(service) == first.id
        assert sum(gemini in path for path in calls) == 2


async def test_every_source_used_up_ends_as_a_quota_cut_with_the_reset(tmp_path, monkeypatch):
    """MH-RETRY-ADVICE-005: the cut is what the chat waits on, and until then nobody asks Google."""
    sources = [_google_source("src_first0001"), _google_source("src_second001")]
    service, clock = _road(tmp_path, monkeypatch, sources)
    calls, used_up = [], [MODEL]
    async with loopback_engine(tmp_path, service, _google(calls, used_up)):
        reset = clock.now() + timedelta(seconds=8765)
        for _ in range(2):  # The answers themselves, then the Sources at rest.
            with pytest.raises(ModelHubError) as ending:
                await _ask(service)
            assert ending.value.code == RECOVERY_EXHAUSTED_CODE
            assert ending.value.turn_outcome.quota_cut.reset_at == reset
            assert not await service.route_eligible_for_held_trial("vibey", "menu-alias")
            clock.advance(60)
        assert len(calls) == 2 and clock.delays == []

        used_up.clear()
        clock.advance(8765 - 120)
        assert await service.route_eligible_for_held_trial("vibey", "menu-alias")
        assert await _ask(service) == sources[0].id


@pytest.mark.parametrize("asked, calls_made", [
    (("vibey",), ["vibey"]),
    (("claude", "vibey"), ["claude", "vibey"]),
    # Only the newest attempt settles a Source, so Vibey asks once more behind Claude Code's and proves it again.
    (("vibey", "claude"), ["vibey", "claude", "vibey"]),
], ids=["later", "in_flight_older", "in_flight_newer"])
async def test_a_claude_code_chat_neither_loses_nor_spoils_a_known_reset(tmp_path, monkeypatch, asked, calls_made):
    """The engine strips Google's details for Claude Code: its bare 429 must not undo what Vibey's answer proved."""
    source = _google_source("src_first0001")
    service, clock = _road(tmp_path, monkeypatch, [source])
    claude = service.store.requested_models["claude"]
    service.store.config.agents["claude"].routes[claude] = ModelHubRouteConfig((ModelHubRouteHopConfig(source.id, MODEL),))
    arrived = {"vibey": asyncio.Event(), "claude": asyncio.Event()}
    release = {"vibey": asyncio.Event(), "claude": asyncio.Event()}
    calls, served = [], []

    async def respond(request):
        who = "claude" if request.path == "/v1/messages" else "vibey"
        calls.append(who)
        if served:
            return web.json_response(GOOGLE_RESPONSE)
        arrived[who].set()
        await release[who].wait()
        if who == "claude":
            return web.json_response(
                {"type": "error", "error": {"type": "rate_limit_error", "message": MESSAGE}}, status=429,
            )
        return web.json_response(ANSWERS["retry_info"][0], status=429)

    async def ask(backend):
        await service.resolve_with_recovery(
            backend=backend, model_id=claude if backend == "claude" else "menu-alias", supply_channel="hub",
            request=ModelHubRequest({}, protocol="anthropic" if backend == "claude" else "google"),
        )

    async with loopback_engine(tmp_path, service, respond):
        reset = clock.now() + timedelta(seconds=8765)
        running = {}
        for who in asked:
            running[who] = asyncio.create_task(ask(who))
            await asyncio.wait_for(arrived[who].wait(), 5)
        for who in ("vibey", "claude"):  # Google's own answer lands first, the bare one after it.
            release[who].set()
            if who in running:
                await asyncio.wait({running[who]}, timeout=5)
                assert isinstance(running[who].exception(), ModelHubError)
        for backend in ("claude", "vibey"):
            with pytest.raises(ModelHubError) as ending:
                await ask(backend)
            assert ending.value.turn_outcome.quota_cut is not None, backend
            assert ending.value.turn_outcome.quota_cut.reset_at == reset, backend
        assert calls == calls_made
        state = service.store.load().sources[0].state_for(MODEL)
        assert (state.retry_at, state.detail_key) == (reset.isoformat(), "models.source.cooldown.quota_exhausted")
        served.append(True)
        clock.advance(8765)
        await ask("vibey")
