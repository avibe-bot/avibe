"""A message a person sends asks a used-up Source once, before the reset everybody else waits for."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import aiohttp
from aiohttp import web
import pytest

from config.v2_config import ModelHubSourceStateConfig
from core.agent_core.ai._common import PIN_MODEL_HEADER, PIN_SOURCE_HEADER
from core.handlers.model_hub import provenance, retry, turn_gateway
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.classification import classify_outcome
from core.handlers.model_hub.request import ModelHubRequest, OpeningTurn
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from tests.test_model_hub_l3 import _outcome, _source
from tests.test_model_hub_retry_lifecycle import configured_service, gateway_client, loopback_engine
from tests.test_model_hub_retry_policy import WIRE, Clock
from tests.test_model_hub_vibey_consumer import _vibey_service
from vibe.model_hub_runtime.supervisor import EngineUnavailableError

DAYS = 5 * 86400
SERVED = {"type": "message", "role": "assistant", "content": [{"type": "text", "text": "ok"}]}


def _refusal(kind="usage_limit_reached", seconds=None, status=429):
    error = {"type": kind, "message": "private provider text"}
    if seconds is not None:
        error["resets_in_seconds"] = seconds
    return status, {"type": "error", "error": error}


class Hub:
    """Vibey's requests through the real gateway, resolver and client, over a scripted loopback engine."""

    def __init__(self, tmp_path, monkeypatch, sources):
        self.clock, self.moment = Clock(), 0.0
        self.service = _vibey_service(tmp_path, sources)
        self.service.now, self.service.recovery = self.clock.now, self.clock.policy()
        clock = self.clock

        class ReceiptClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.now()

        monkeypatch.setattr("vibe.model_hub_runtime.client.datetime", ReceiptClock)
        monkeypatch.setattr(provenance, "datetime", ReceiptClock)
        for module in (provenance, retry):
            monkeypatch.setattr(module, "turn_clock", lambda: self.moment)
        self.gateway = ModelHubTurnGateway(self.service)
        self.gateway.person_began_turn = lambda turn_id: turn_id.startswith("person")
        self.router = ModelHubRuntimeRouter(service=self.service, turn_gateway=self.gateway)
        self.bodies: list[dict] = []
        self.script, self.asked, self.arrived, self.release = [], [], asyncio.Event(), asyncio.Event()
        self.release.set()
        self.model = sources[0].models[0].id
        self.answer = None

    async def respond(self, request):
        self.bodies.append(await request.json())
        prefix = self.bodies[-1]["model"].split("/")[0]
        records = self.service.adapter.state_store.list_sources()
        self.asked.append(next(record.source_id for record in records if record.prefix == prefix))
        status, body, *headers = self.script.pop(0) if self.script else (200, SERVED)
        self.arrived.set()
        await self.release.wait()
        if status is None:
            request.transport.close()
        return web.json_response(body, status=status or 200, headers=dict(*headers))

    async def say(self, turn_id, *, tick=1.0, headers=None):
        """One model request of a Turn; returns the HTTP status and what the Turn would end on."""
        self.moment += tick
        hop = await self.router.resolve_hop("menu-alias", process_scope=f"vibey:{turn_id}", turn_id=turn_id)
        async with aiohttp.ClientSession(trust_env=False) as client:
            async with client.post(
                f'{hop["base_url"]}/messages', json={"model": hop["runtime_model"], "messages": []},
                headers={"Authorization": f'Bearer {hop["token"]}', **hop["request_headers"], **(headers or {})},
            ) as response:
                await response.read()
        return response.status, self.gateway.correlation.quota_cut_facts(turn_id, backend="vibey")

    async def use_up(self, seconds=DAYS):
        self.script.append(_refusal(seconds=seconds))
        _status, cut = await self.say("auto-first")
        self.asked.clear()
        self.arrived.clear()
        reset = self.clock.now() + timedelta(seconds=seconds)
        assert cut.reset_at == reset
        return reset

    def saved(self, index=0):
        return self.service.store.load().sources[index].state_for(self.model)


def _team(source_id="src_team00001", label="Team"):
    source = _source(source_id, label, vendor="custom", protocol="anthropic")
    source.base_url = "https://relay.example"
    return source


@pytest.fixture
async def hub(tmp_path, monkeypatch, request):
    sources = getattr(request, "param", None) or [_team()]
    hub = Hub(tmp_path, monkeypatch, sources)
    async with loopback_engine(tmp_path, hub.service, lambda request: (hub.answer or hub.respond)(request)):
        try:
            yield hub
        finally:
            hub.release.set()
            await hub.gateway.close()


async def test_an_early_answer_ends_the_wait_for_everybody(hub):
    """MH-PERSON-ASKS-001"""
    reset = await hub.use_up()
    status, cut = await hub.say("auto-second")
    assert status != 200 and cut.reset_at == reset and hub.asked == []

    assert (await hub.say("person-1"))[0] == 200
    assert len(hub.asked) == 1 and hub.saved().status != "cooldown"
    assert await hub.service.route_eligible_for_held_trial("vibey", "menu-alias")
    assert (await hub.say("auto-third"))[0] == 200


@pytest.mark.parametrize("answer, seconds", [
    (_refusal(seconds=3600), 3600),
    (_refusal(seconds=600000), 600000),
    # Nothing here says when the quota is back. Claude Code hears Google's refusal as the bare 429.
    (_refusal(), DAYS),
    (_refusal("rate_limit_error"), DAYS),
    (_refusal("api_error", status=503), DAYS),
], ids=["earlier", "later", "no_time", "bare_429", "outage"])
async def test_a_refused_question_moves_the_wait_only_by_a_new_time(hub, answer, seconds):
    """MH-PERSON-ASKS-002: one call for the message and its retries, then the newest time for everybody."""
    await hub.use_up()
    reset = hub.clock.now() + timedelta(seconds=seconds)
    hub.script.append(answer)
    for _ in range(3):  # The program sends the same request again.
        status, cut = await hub.say("person-1")
        assert status != 200 and cut.reset_at == reset
    assert len(hub.asked) == 1 and hub.clock.delays == []
    assert (await hub.say("auto-second"))[1].reset_at == reset and len(hub.asked) == 1
    state = hub.saved()
    assert (state.retry_at, state.detail_key) == (reset.isoformat(), "models.source.cooldown.quota_exhausted")

    # Chats that wait since before the question go on at the new time, not at the one they were told.
    hub.clock.advance(seconds - 1)
    assert not await hub.service.route_eligible_for_held_trial("vibey", "menu-alias")
    hub.clock.advance(1)
    assert await hub.service.route_eligible_for_held_trial("vibey", "menu-alias")


async def test_an_earlier_time_survives_a_save_that_fails(hub, monkeypatch):
    await hub.use_up()
    hub.script.append(_refusal(seconds=3600))

    async def broken(*_args):
        raise OSError("fixture disk")

    monkeypatch.setattr(hub.service, "_save_runtime_config", broken)
    await hub.say("person-1")
    hub.clock.advance(3600)
    assert await hub.service.route_eligible_for_held_trial("vibey", "menu-alias")


async def test_every_new_message_is_a_new_question(hub):
    await hub.use_up()
    hub.script.extend([_refusal(), _refusal()])
    await hub.say("person-1")
    await hub.say("person-2")
    assert len(hub.asked) == 2
    assert (await hub.say("person-3"))[0] == 200


async def test_a_refusal_in_the_same_moment_as_the_turn_is_not_older(hub):
    """MH-PERSON-ASKS-003: in doubt nobody is asked twice."""
    reset = await hub.use_up()
    status, cut = await hub.say("person-1", tick=0)
    assert status != 200 and cut.reset_at == reset and hub.asked == []


@pytest.mark.parametrize("who", ["automatic", "error", "slow"])
async def test_without_a_quick_yes_nobody_is_asked(hub, monkeypatch, who):
    """MH-PERSON-ASKS-004: the message then ends exactly as it does without the question."""
    reset = await hub.use_up()

    def looked_up(_turn_id):
        if who == "error":
            raise RuntimeError("fixture database")
        if who == "slow":
            time.sleep(0.5)
        return who == "slow"

    hub.gateway.person_began_turn = looked_up
    monkeypatch.setattr(turn_gateway, "_WHO_ASKS_SECONDS", 0.05)
    status, cut = await hub.say("person-1")
    assert status != 200 and cut.reset_at == reset and hub.asked == []


@pytest.mark.parametrize("hub", [[_team(), _team("src_second001", "Second")]], indirect=True)
async def test_only_the_first_used_up_account_is_asked(hub):
    hub.script.extend([_refusal(seconds=DAYS), _refusal(seconds=2 * DAYS - 86400 * 4)])
    await hub.say("auto-first")
    assert sorted(hub.asked) == ["src_second001", "src_team00001"]
    hub.asked.clear()
    hub.script.append(_refusal())
    await hub.say("person-1")
    assert hub.asked == ["src_team00001"]

    config = hub.service.store.load()
    config.sources[0].model_states = {}
    config.sources[0].state = ModelHubSourceStateConfig(
        status="needs_action", detail_key="models.source.needs_action.credential_revoked",
    )
    hub.service.store.save(config)
    hub.asked.clear()
    assert (await hub.say("person-2"))[0] == 200
    assert hub.asked == ["src_second001"]


@pytest.mark.parametrize("answer", [(200, SERVED), _refusal(seconds=3600), _refusal()], ids=["served", "new_time", "no_time"])
async def test_chats_that_ask_together_share_one_answer(hub, answer):
    """MH-PERSON-ASKS-005: one trial slot. Whoever comes while the question is out waits for its answer."""
    reset = await hub.use_up()
    if answer[1].get("error", {}).get("resets_in_seconds"):
        reset = hub.clock.now() + timedelta(seconds=3600)
    hub.service.recovery.sleep = lambda _seconds: asyncio.Event().wait()
    hub.script.append(answer)
    hub.release.clear()
    hub.moment += 1
    chats = [asyncio.create_task(hub.say(f"person-{number}", tick=0)) for number in (1, 2, 3)]
    await asyncio.wait_for(hub.arrived.wait(), 5)
    chats += [asyncio.create_task(hub.say(turn, tick=0)) for turn in ("person-4", "auto-second")]
    await asyncio.sleep(0.3)
    assert len(hub.asked) == 1 and not [chat.result() for chat in chats if chat.done()]
    hub.release.set()
    results = await asyncio.wait_for(asyncio.gather(*chats), 10)
    if answer[0] == 200:
        assert [status for status, _ in results] == [200] * 5
    else:
        assert len(hub.asked) == 1 and all(status != 200 and cut.reset_at == reset for status, cut in results)


async def test_who_waits_too_long_for_the_question_still_gets_the_waiting_line(hub):
    """MH-PERSON-ASKS-006: a slow first byte must not turn a wait into an error."""
    reset = await hub.use_up()
    hub.release.clear()
    question = asyncio.create_task(hub.say("person-1"))
    await asyncio.wait_for(hub.arrived.wait(), 5)
    # The fixture clock lets the two-minute window pass at once.
    status, cut = await asyncio.wait_for(hub.say("auto-second"), 5)
    assert status != 200 and cut is not None and cut.reset_at == reset
    hub.release.set()
    assert (await question)[0] == 200 and len(hub.asked) == 1


async def test_stop_gives_the_slot_back(hub):
    """MH-PERSON-ASKS-007: an unanswered question holds nobody, and the wait stands."""
    reset = await hub.use_up()
    hub.service.recovery.sleep = lambda _seconds: asyncio.Event().wait()
    hub.release.clear()
    stopped = asyncio.create_task(hub.say("person-1"))
    await asyncio.wait_for(hub.arrived.wait(), 5)
    waiting = asyncio.create_task(hub.say("person-2"))
    await asyncio.sleep(0.2)
    stopped.cancel()
    await asyncio.gather(stopped, return_exceptions=True)
    hub.arrived.clear()
    await asyncio.wait_for(hub.arrived.wait(), 5)
    hub.release.set()
    # Nobody heard an answer, so the one who waited asks for himself.
    assert (await asyncio.wait_for(waiting, 10))[0] == 200
    assert len(hub.asked) == 2 and reset is not None
    assert all(state.owner is None for state in hub.service.recovery._sources.values())


async def test_a_failure_behind_the_answer_gives_the_slot_back(hub, monkeypatch):
    """The provider answered 401, and Avibe could not read whether that sign-in renews itself."""
    await hub.use_up()

    async def broken(_credential_ref):
        raise RuntimeError("fixture credential store")

    hub.script.append((401, {"type": "error", "error": {"type": "authentication_error", "message": "private"}}))
    with monkeypatch.context() as patched:
        patched.setattr(hub.service.adapter, "credential_supports_refresh", broken)
        assert (await hub.say("person-1"))[0] != 200
    assert all(state.owner is None for state in hub.service.recovery._sources.values())
    assert (await hub.say("person-2"))[0] == 200


@pytest.mark.parametrize("when", ["before", "under"])
async def test_an_engine_that_goes_away_leaves_the_wait_and_a_free_slot(hub, monkeypatch, when):
    """MH-PERSON-ASKS-009: a fault of our own must not turn his waiting line into an error."""
    reset = await hub.use_up()

    def gone():
        raise EngineUnavailableError("fixture: no running engine client")

    with monkeypatch.context() as patched:
        if when == "before":
            patched.setattr(hub.service.adapter.supervisor, "client", gone)
        else:
            hub.script.append((None, {}))
        status, cut = await asyncio.wait_for(hub.say("person-1"), 10)
    assert status != 200 and cut.reset_at == reset and len(hub.asked) == (when == "under")
    assert all(state.owner is None for state in hub.service.recovery._sources.values())
    assert (await hub.say("person-2"))[0] == 200


@pytest.mark.parametrize("since", [None, _refusal("rate_limit_error"), _refusal(seconds=3600)], ids=["free", "rate_limit", "quota"])
async def test_an_ordinary_call_that_is_lost_is_not_sent_again(hub, since):
    """MH-PERSON-ASKS-010: another chat ended the wait while this one looked up who wrote. Its call may have run."""
    await hub.use_up()
    known = threading.Event()
    hub.gateway.person_began_turn = lambda turn_id: known.wait(5) if turn_id == "person-1" else True
    hub.moment += 1
    slow = asyncio.create_task(hub.say("person-1", tick=0))
    await asyncio.sleep(0.2)
    assert (await hub.say("person-2", tick=0))[0] == 200
    hub.script.append((None, {}))
    hub.arrived.clear()
    hub.release.clear()
    known.set()
    await asyncio.wait_for(hub.arrived.wait(), 5)
    if since is not None:  # Meanwhile the Source was refused anew, for a reason that is not this call's.
        source = hub.service.store.load().sources[0]
        reason, reset = ("quota_exhausted", 3600) if "resets_in_seconds" in since[1]["error"] else ("rate_limited", None)
        hub.service.recovery.failed(
            source, reason, model_id=hub.model, response_received_at=hub.clock.now(), retry_after="600",
            generation=hub.service._reserve_settlement_generation(source.id, model_id=hub.model),
            quota_reset_advice=str(reset) if reset else None,
        )
    hub.release.set()
    status, cut = await slow
    # The fault as it is, neither sent again nor dressed as a wait.
    assert status != 200 and cut is None and len(hub.asked) == 2
    told = hub.gateway.correlation.terminal_projection("person-1", backend="vibey")
    assert told.quota_notice is None and told.supply_facts is None


async def test_leave_to_ask_is_checked_again_at_the_door(hub):
    """Another chat was refused while this one still looked up who wrote: that is its answer, too."""
    await hub.use_up()
    known = threading.Event()

    def looked_up(turn_id):
        return known.wait(5) if turn_id == "person-1" else True

    hub.gateway.person_began_turn = looked_up
    hub.moment += 1
    slow = asyncio.create_task(hub.say("person-1", tick=0))
    await asyncio.sleep(0.2)
    reset = hub.clock.now() + timedelta(seconds=3600)
    hub.script.append(_refusal(seconds=3600))
    assert (await hub.say("person-2", tick=0))[1].reset_at == reset
    known.set()
    status, cut = await slow
    assert status != 200 and cut.reset_at == reset and len(hub.asked) == 1


async def test_a_question_goes_out_at_the_standard_tier(hub, monkeypatch):
    """A fast tier that refuses would cost a second call, and its refusal could hide the new time."""
    class Fast:
        def body_for(self, *_args):
            return {"speed": "fast"}

    async def fast(_request):
        return Fast()

    await hub.use_up()
    monkeypatch.setattr(hub.service, "_fast_mode_catalog_for", fast)
    hub.script.append(_refusal(seconds=3600))
    await hub.say("person-1")
    assert len(hub.asked) == 1 and "speed" not in hub.bodies[-1]


async def test_a_turn_asks_once_whatever_the_provider_says(hub):
    """A refused request says nothing about the quota, and still the program's next one waits."""
    reset = await hub.use_up()
    hub.script.append((400, {"type": "error", "error": {"type": "invalid_request_error", "message": "private"}}))
    assert (await hub.say("person-1"))[0] == 400
    status, cut = await hub.say("person-1")
    assert status != 200 and cut.reset_at == reset and len(hub.asked) == 1


@pytest.mark.parametrize("hub", [[_source("src_claude001", "Claude", vendor="anthropic", protocol="anthropic")]], indirect=True)
@pytest.mark.parametrize("late", [False, True], ids=["during_the_rest", "after_it"])
async def test_the_new_wait_is_the_time_the_cut_names(hub, late):
    """A quota named by its code still takes its time from Claude's own window headers."""
    await hub.use_up(400 if late else DAYS)
    reset = (hub.clock.now() + timedelta(hours=4)).replace(microsecond=0)
    prefix = "anthropic-ratelimit-unified-"
    hub.script.append((*_refusal("quota_exhausted"), {
        f"{prefix}status": "rejected", f"{prefix}5h-status": "rejected", f"{prefix}5h-reset": str(int(reset.timestamp())),
    }))
    if late:
        hub.release.clear()
    question = asyncio.create_task(hub.say("person-1"))
    if late:
        await asyncio.wait_for(hub.arrived.wait(), 5)
        hub.clock.advance(400)
        hub.release.set()
    assert (await question)[1].reset_at == reset
    assert datetime.fromisoformat(hub.saved().retry_at) == reset


async def test_a_replaced_deadline_does_not_come_back_from_the_disk(hub, monkeypatch):
    await hub.use_up()

    async def broken(*_args):
        raise OSError("fixture disk")

    hub.script.append(_refusal(seconds=3600))
    with monkeypatch.context() as patched:
        patched.setattr(hub.service, "_save_runtime_config", broken)
        await hub.say("person-1")
    hub.clock.advance(3600)
    hub.script.append(_refusal(seconds=7200))
    reset = hub.clock.now() + timedelta(seconds=7200)
    assert (await hub.say("auto-second"))[1].reset_at == reset
    assert hub.saved().retry_at == reset.isoformat()
    hub.clock.advance(7200)
    assert await hub.service.route_eligible_for_held_trial("vibey", "menu-alias")


async def test_a_question_that_outlasts_the_rest_leaves_nobody_with_an_error(hub):
    await hub.use_up(seconds=400)
    hub.release.clear()
    question = asyncio.create_task(hub.say("person-1"))
    await asyncio.wait_for(hub.arrived.wait(), 5)
    hub.clock.advance(400)
    status, cut = await asyncio.wait_for(hub.say("auto-second"), 5)
    assert status != 200 and cut is not None and cut.reset_at is None
    hub.release.set()
    assert (await question)[0] == 200


async def test_a_lost_responses_stream_is_not_asked_again(tmp_path, monkeypatch):
    """An ordinary request may send such a loss once more; a question has gone out once."""
    service, clock, models = configured_service(tmp_path)
    monkeypatch.setattr(retry, "turn_clock", lambda: -1.0)
    asked = []

    async def respond(request):
        asked.append(request.path)
        event = {"type": "error", "error": {"type": "server_error", "code": "upstream_stream_read_error", "message": "lost"}}
        return web.Response(
            text=f"event: error\ndata: {json.dumps(event)}\n\n", content_type="text/event-stream",
        )

    async with loopback_engine(tmp_path, service, respond):
        reset = _rest(service, clock)
        async with gateway_client(service, "codex", models["codex"]) as (gateway, client, url, headers):
            gateway.person_began_turn = lambda _turn_id: True
            async with client.post(url, headers=headers, json={"model": "shared-model", "input": "x", "stream": True}) as response:
                await response.read()
            assert len(asked) == 1
            assert service.recovery.quota_reset(service.store.load().sources[0], "shared-model") == reset
            assert all(state.owner is None for state in service.recovery._sources.values())


def _rest(service, clock):
    source = service.store.load().sources[0]
    reset = clock.now() + timedelta(seconds=DAYS)
    service.recovery.failed(
        source, "quota_exhausted", model_id="shared-model",
        generation=service._reserve_settlement_generation(source.id, model_id="shared-model"),
        quota_reset_advice=str(DAYS), response_received_at=clock.now(), provider_reset=reset,
    )
    return reset


@pytest.mark.parametrize("backend", ["claude", "codex"])
async def test_the_native_programs_ask_once_too(tmp_path, monkeypatch, backend):
    service, clock, models = configured_service(tmp_path)
    monkeypatch.setattr(retry, "turn_clock", lambda: -1.0)  # Refused before the Turn below was opened.
    asked = []

    async def respond(request):
        asked.append(request.path)
        return web.Response(body=WIRE["openai_responses"][3], content_type="application/json")

    async with loopback_engine(tmp_path, service, respond):
        _rest(service, clock)
        for person in (False, True):
            async with gateway_client(service, backend, models[backend]) as (gateway, client, url, headers):
                gateway.person_began_turn = lambda _turn_id, person=person: person
                async with client.post(url, headers=headers, json={"model": "shared-model", "messages": []}) as response:
                    await response.read()
            assert (response.status == 200, len(asked)) == (person, int(person))


async def test_opencode_asks_once_for_the_turn_its_request_names(tmp_path, monkeypatch):
    """One server serves every chat: the title it writes beside the answer names no Turn, so nobody asks for it."""
    service, clock, models = configured_service(tmp_path)
    config = service.store.load()
    next(model for model in config.agents["opencode"].models if model.id == models["opencode"]).native_protocol = "openai_responses"
    service.store.save(config)
    monkeypatch.setattr(retry, "turn_clock", lambda: -1.0)  # Refused before the Turns below were opened.
    asked = []

    async def respond(request):
        asked.append(request.path)
        return web.Response(body=WIRE["openai_responses"][3], content_type="application/json")

    async with loopback_engine(tmp_path, service, respond):
        _rest(service, clock)
        gateway = ModelHubTurnGateway(service)
        gateway.person_began_turn = lambda turn_id: turn_id == "person"
        router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
        try:
            overlay = await router.prepare_opencode_overlay()
            for turn_id in ("letter", "person"):
                launch = await router.resolve_opencode_overlay_launch(overlay, models["opencode"], turn_id=turn_id)
                named = launch.gateway_request_metadata
                assert named["avibe_turn_id"] == turn_id
                served = []
                for route in ({**named, "avibe_turn_id": ""}, named):
                    async with aiohttp.ClientSession(trust_env=False) as client, client.post(
                        f"{launch.gateway_base_url}/v1/responses", json={"model": launch.runtime_model, "input": "hi"},
                        headers={"Authorization": f"Bearer {launch.gateway_token}", "x-avibe-opencode-route": json.dumps(route)},
                    ) as response:
                        await response.read()
                    served.append(response.status == 200)
                assert (served, len(asked)) == (([False, True], 1) if turn_id == "person" else ([False, False], 0))
        finally:
            await gateway.close()


async def _failed_before(hub, *, others_since=True):
    """The chat "alone" failed here a minute ago. Since then the Source has answered somebody else, or nobody."""
    if not others_since:
        assert (await hub.say("auto-other"))[0] == 200
        hub.clock.advance(1)
    failed = hub.clock.now()
    hub.gateway.turn_failed_before = lambda turn, *route: failed if turn.startswith("alone") and route == ("vibey", "menu-alias") else None
    hub.clock.advance(60)
    if others_since:
        assert (await hub.say("auto-other"))[0] == 200
    hub.asked.clear()


@pytest.mark.parametrize("answer", [_refusal("rate_limit_error"), _refusal("api_error", status=503)], ids=["rate_limit", "overloaded"])
async def test_a_request_that_is_refused_alone_puts_nobody_to_rest(hub, answer):
    """HFR-519: one call a try, nobody else waits for it, and its chat still goes on by itself."""
    await _failed_before(hub)
    hub.script.append(answer)
    status, cut = await hub.say("alone-1")
    assert status == 424 and cut.away and cut.alone and cut.source_id == "src_team00001"  # No program asks again after a 424.
    assert len(hub.asked) == 1 and hub.clock.delays == [] and hub.saved().status != "cooldown"
    assert (await hub.say("auto-other"))[0] == 200 and hub.clock.delays == []
    # Anybody else who is refused still makes everybody wait.
    hub.script.append(answer)
    assert (await hub.say("auto-other"))[0] == 200 and hub.clock.delays


@pytest.mark.parametrize("who", ["a provider that answered nobody since", "a chat that did not fail before", "a single walk"])
async def test_every_other_refusal_says_something_about_the_provider(hub, who):
    await _failed_before(hub, others_since="nobody" not in who)
    if "walk" in who:  # No request holds the trial slot for it then, so nothing may come between.
        hub.service.recovery.window_seconds = 0
    hub.script.extend([_refusal("rate_limit_error")] * 9)
    _status, cut = await hub.say("auto-first" if "chat" in who else "alone-1")
    assert cut.away and not cut.alone and hub.saved().status == "cooldown"


async def test_nor_does_its_call_to_the_source_that_holds_its_thoughts(hub):
    await _failed_before(hub)
    hub.script.append(_refusal("rate_limit_error"))
    status, _ = await hub.say("alone-1", headers={PIN_SOURCE_HEADER: "src_team00001", PIN_MODEL_HEADER: hub.model})
    assert status == 409 and len(hub.asked) == 1 and hub.saved().status != "cooldown"


@pytest.mark.parametrize("change, alone", [
    ({}, True), ({"kind": RawOutcomeKind.NETWORK_ERROR, "http_status": None}, False), ({"stream_started": True}, False),
    ({"http_status": 401}, False), ({"http_status": 429, "error_code": "usage_limit_reached"}, False),
    ({"http_status": 429, "upstream_detail": "Individual quota reached. Resets in 1h2m3s."}, False),
], ids=["refused", "lost_connection", "broke_off", "bad_key", "quota", "quota_in_words"])
async def test_only_what_the_provider_answered_is_a_refusal(hub, change, alone):
    await _failed_before(hub)

    async def failed_before(backend, model):
        return hub.gateway.turn_failed_before("alone", backend, model)

    request = ModelHubRequest({}, protocol="anthropic", opening_turn=OpeningTurn(lambda: None, None, failed_before))
    outcome = replace(_outcome(RawOutcomeKind.HTTP_ERROR, status=503, code=None, source_id="src_team00001"), **change)
    assert await hub.service._refused_alone(
        request, "src_team00001", hub.model, backend="vibey", model_id="menu-alias",
        decision=classify_outcome(outcome), outcome=outcome,
    ) is alone
    assert bool(request.own_rests) is alone and request.with_payload({}).own_rests is request.own_rests


SECOND = {
    "answers": (200, SERVED), "refuses": _refusal("rate_limit_error"), "lacks_the_model": (404, {"type": "error", "error": {
        "type": "not_found_error", "code": "model_not_found", "message": "model: shared-model"}}),
    "used_up": _refusal(seconds=5 * 3600), "bad_key": _refusal("authentication_error", status=401),
    "forbids": _refusal("permission_error", status=403),
}


@pytest.mark.parametrize("hub", [[_team(), _team("src_second001", "Second")]], indirect=True)
@pytest.mark.parametrize("rest", [None, "briefly", "used_up", "renewed"])
@pytest.mark.parametrize("second", SECOND)
async def test_beside_a_second_source_it_ends_as_any_other_refused_request(hub, monkeypatch, second, rest):
    """Only the rest of the first Source is its own; what the chat hears and waits for is the same."""
    await _failed_before(hub)
    answers = {"src_team00001": _refusal("rate_limit_error"), "src_second001": SECOND[second]}
    answered = type(hub).respond

    async def by_source(request):
        prefix = json.loads(await request.text())["model"].split("/")[0]
        source, = [r.source_id for r in hub.service.adapter.state_store.list_sources() if r.prefix == prefix]
        hub.script[:] = [answers[source]]
        return await answered(hub, request)

    hub.answer = by_source
    before = hub.service.store.load()
    ends = {}
    for who in ("auto-first", "alone-1"):
        hub.service.store.save(before)
        hub.service.recovery._sources.clear()
        hub.service._unoffered_until.clear()
        resting = hub.service.store.load().sources[1]

        def use_up(generation):
            hub.service.recovery.failed(
                resting, "quota_exhausted", model_id=hub.model, generation=generation,
                upstream_retry_at=hub.clock.now() + timedelta(hours=5),
            )

        async def refused_while_it_waits(seconds):
            hub.service.recovery.sleep = hub.clock.sleep
            use_up(10**6)
            await hub.clock.sleep(seconds)

        if rest == "used_up":
            use_up(0)
        elif rest:
            hub.service.recovery.failed(resting, "rate_limited", model_id=hub.model, generation=0)
        hub.service.recovery.sleep = refused_while_it_waits if rest == "renewed" else hub.clock.sleep
        hub.asked.clear()
        began = hub.clock.now()
        status, cut = await hub.say(who)
        outcome = hub.gateway.correlation.terminal_projection(who, backend="vibey")
        facts = outcome and outcome.supply_facts
        ends[who] = (
            status, cut and replace(cut, alone=False, reset_at=cut.reset_at and cut.reset_at - began),
            facts and (facts.supply_state, facts.blockers), outcome and outcome.quota_notice and outcome.quota_notice.source,
        )
        if who == "alone-1":
            assert hub.asked.count("src_team00001") == 1 and hub.saved().status != "cooldown"
            assert cut is None or cut.alone == cut.away
    assert ends["alone-1"] == ends["auto-first"]


async def test_the_trial_after_a_rest_goes_back_to_the_others(hub):
    """Everybody waits, and the one that is always refused goes first: the next one goes at once."""
    await _failed_before(hub)
    hub.script.extend([_refusal("rate_limit_error")] * 9)
    await hub.say("auto-other")
    assert hub.saved().status == "cooldown"
    hub.clock.advance(300)
    hub.script[:] = [_refusal("rate_limit_error")]
    hub.clock.delays.clear()
    assert (await hub.say("alone-1"))[1].alone
    assert (await hub.say("auto-third"))[0] == 200 and hub.clock.delays == []
