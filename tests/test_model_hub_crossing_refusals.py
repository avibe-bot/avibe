"""Requests to one Source that cross: a newer one outranks an older refusal by its answer, not by being sent."""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

from tests.test_model_hub_person_asks import SERVED, Hub, _refusal
from tests.test_model_hub_person_asks import hub as hub  # noqa: PLC0414

LIMIT = _refusal("rate_limit_error")
DOWN = _refusal("api_error", status=503)
ANSWER = (200, SERVED)


class Gates:
    """Every question waits for its own word. The answers are ``hub.script``, in the order in which they are asked."""

    def __init__(self, hub: Hub):
        self.hub, self.events, self.open = hub, [], False
        hub.release = self

    async def wait(self):
        event = asyncio.Event()
        self.events.append(event)
        if not self.open:
            await event.wait()

    def set(self):
        """Everybody is answered from now on, so that a test which fails ends."""
        self.open, self.hub.script = True, []
        for event in self.events:
            event.set()

    async def until(self, count):
        async with asyncio.timeout(5):
            while len(self.events) < count:
                await asyncio.sleep(0.002)

    async def crowd(self, count, *answers):
        """``count`` chats whose questions are out, one after the other."""
        self.hub.script = list(answers)
        asked, chats = len(self.events), []
        for number in range(count):
            chats.append(asyncio.create_task(self.hub.say(f"auto-{asked + number}")))
            await self.until(asked + number + 1)
        return chats


async def _ends(chat):
    return await asyncio.wait_for(chat, 5)


def _rest(hub) -> float:
    return (datetime.fromisoformat(hub.saved().retry_at) - hub.clock.now()).total_seconds()


@pytest.fixture
def waits_for_real(hub, monkeypatch):
    """A wait ends only by news. The clock of this harness jumps to its end, once for every chat that waits."""
    monkeypatch.setattr(hub.service.recovery, "sleep", lambda _seconds: asyncio.Event().wait())


@pytest.fixture
def one_refusal_settled(hub, monkeypatch):
    """Call it after each refusal that was let go: it returns when the Hub has done with that one, saved state included."""
    settle, done = hub.service._settle_fallback_source, asyncio.Semaphore(0)

    async def settled(*args, **kwargs):
        try:
            return await settle(*args, **kwargs)
        finally:
            done.release()

    monkeypatch.setattr(hub.service, "_settle_fallback_source", settled)
    return lambda: asyncio.wait_for(done.acquire(), 5)


@pytest.mark.parametrize("order", [(0, 1), (1, 0), (0, 1, 2, 3, 4), (4, 3, 2, 1, 0), (2, 0, 4, 1, 3)])
async def test_chats_whose_refusals_cross_ask_once_each_and_then_it_rests(hub, order):
    """MH-CROSSING-001: and the first of them already knows when it goes on."""
    gates = Gates(hub)
    chats = await gates.crowd(len(order), *[_refusal(seconds=30)] * len(order))
    gates.events[order[0]].set()
    status, cut = await _ends(chats[order[0]])
    assert status != 200 and cut.reset_at == datetime.fromisoformat(hub.saved().retry_at)
    for number in order[1:]:
        gates.events[number].set()
        await _ends(chats[number])
    assert len(gates.events) == len(order)
    # One step, not five: the next refusal at the end of the rest is only the second.
    assert (datetime.fromisoformat(hub.saved().retry_at) - hub.clock.now()).total_seconds() == pytest.approx(120, abs=0.5)


@pytest.mark.parametrize("refusal, least", [(LIMIT, 60), (DOWN, 30)], ids=["rate_limit", "outage"])
async def test_an_outage_that_hits_five_chats_together_is_one_step_too(hub, waits_for_real, one_refusal_settled, refusal, least):
    gates = Gates(hub)
    chats = await gates.crowd(5, *[refusal] * 5)
    for event in gates.events:
        event.set()
        await one_refusal_settled()
        assert _rest(hub) == pytest.approx(least, abs=0.5)
    assert len(gates.events) == 5 and not any(chat.done() for chat in chats)
    for chat in chats:
        chat.cancel()
    await asyncio.gather(*chats, return_exceptions=True)


async def test_an_older_refusal_does_not_put_a_source_to_rest_that_has_answered_since(hub):
    gates = Gates(hub)
    older, newer = await gates.crowd(2, _refusal(seconds=18000), ANSWER, ANSWER)
    gates.events[1].set()
    assert (await _ends(newer))[0] == 200
    gates.events[0].set()
    await gates.until(3)  # It asks again at once, for the Source has just proved that it serves.
    assert hub.saved().status != "cooldown"
    gates.events[2].set()
    assert (await _ends(older))[0] == 200


@pytest.mark.parametrize("longer", [0, 1], ids=["older_names_longer", "newer_names_longer"])
async def test_a_rest_is_never_shortened_by_the_other_refusal(hub, longer):
    gates = Gates(hub)
    answers = [_refusal(seconds=30), _refusal(seconds=30)]
    answers[longer] = _refusal(seconds=18000)
    chats = await gates.crowd(2, *answers)
    for number in (longer, 1 - longer):
        gates.events[number].set()
        _status, cut = await _ends(chats[number])
        assert _rest(hub) == pytest.approx(18000, abs=0.5)
        assert cut.reset_at == datetime.fromisoformat(hub.saved().retry_at)


async def test_a_straggler_does_not_take_the_slot_of_the_one_that_tries_it_again(hub, waits_for_real, one_refusal_settled):
    gates = Gates(hub)
    first, straggler = await gates.crowd(2, _refusal(seconds=30), _refusal(seconds=30), ANSWER, ANSWER)
    gates.events[0].set()
    await one_refusal_settled()
    await _ends(first)
    hub.clock.advance(121)
    trial = asyncio.create_task(hub.say("auto-trial"))
    await gates.until(3)
    gates.events[1].set()  # Out since before the rest, and heard only now.
    await one_refusal_settled()
    assert len(gates.events) == 3 and hub.service.recovery.on_trial("src_team00001", hub.model)
    gates.events[2].set()
    assert (await _ends(trial))[0] == 200
    await gates.until(4)
    gates.events[3].set()
    assert (await _ends(straggler))[0] == 200 and hub.saved().status != "cooldown"


async def test_the_old_keys_refusal_does_not_put_the_new_key_to_rest(hub):
    gates = Gates(hub)
    [old] = await gates.crowd(1, _refusal(seconds=18000), ANSWER, ANSWER)
    config = hub.service.store.load()
    config.sources[0].credential_generation = "the-new-key"
    hub.service.store.save(config)
    [new] = await gates.crowd(1, ANSWER, ANSWER)
    gates.events[0].set()
    await gates.until(3)
    assert hub.saved().status != "cooldown"
    gates.set()
    assert (await _ends(new))[0] == (await _ends(old))[0] == 200
