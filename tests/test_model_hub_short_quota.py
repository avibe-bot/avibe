"""A provider that says when its used-up quota returns is taken at its word, with two minutes as the least."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from core.handlers.model_hub.retry import NAMED_QUOTA_LEAST
from tests.test_model_hub_person_asks import Hub, _refusal, _team
from tests.test_model_hub_person_asks import hub as hub  # noqa: PLC0414


def _wait(hub: Hub, index=0) -> float:
    return (datetime.fromisoformat(hub.saved(index).retry_at) - hub.clock.now()).total_seconds()


async def _may_go(hub: Hub) -> bool:
    return bool(await hub.service.route_eligible_for_held_trial("vibey", "menu-alias"))


@pytest.mark.parametrize("says, waits", [(1, 120), (30, 120), (120, 120), (180, 180), (299, 299), (18000, 18000), (604800, 604800)])
async def test_the_chat_names_the_time_at_which_it_goes_on(hub, says, waits):
    """MH-RETRY-ADVICE-007"""
    hub.script.append(_refusal(seconds=says))
    _status, cut = await hub.say("auto-first")
    _status, blocked = await hub.say("auto-second")
    assert _wait(hub) == pytest.approx(waits, abs=0.5)
    assert cut.reset_at == blocked.reset_at == datetime.fromisoformat(hub.saved().retry_at)
    assert len(hub.asked) == 1 and hub.clock.delays == []
    hub.clock.advance(waits - 1)
    assert not await _may_go(hub)
    hub.clock.advance(1.5)
    assert await _may_go(hub)


async def test_a_provider_that_names_no_time_rests_five_minutes_as_before(hub):
    hub.script.append(_refusal())
    _status, cut = await hub.say("auto-first")
    assert cut.reset_at is None and 300 <= _wait(hub) <= 360


async def test_refused_again_at_the_end_it_is_asked_ever_more_rarely(hub):
    """And the chat names the longer time too. An answer starts the count anew."""
    for least in (*NAMED_QUOTA_LEAST, NAMED_QUOTA_LEAST[-1]):
        hub.script.append(_refusal(seconds=30))
        _status, cut = await hub.say("auto")
        assert _wait(hub) == pytest.approx(least, abs=0.5)
        assert cut.reset_at == datetime.fromisoformat(hub.saved().retry_at)
        hub.clock.advance(least + 1)
    assert (await hub.say("auto"))[0] == 200
    hub.script.append(_refusal(seconds=30))
    await hub.say("auto")
    assert _wait(hub) == pytest.approx(120, abs=0.5)


async def test_a_longer_word_of_the_provider_holds_at_every_step(hub):
    for _ in range(3):
        hub.script.append(_refusal(seconds=18000))
        await hub.say("auto")
        assert _wait(hub) == pytest.approx(18000, abs=0.5)
        hub.clock.advance(18001)


async def test_a_persons_question_is_no_refusal_at_the_end_of_a_rest(hub):
    """It is asked at once, as before. Who writes three times does not make everybody wait longer."""
    for least in NAMED_QUOTA_LEAST[:2]:
        hub.script.append(_refusal(seconds=30))
        await hub.say("auto")
        hub.clock.advance(least + 1)
    hub.script.append(_refusal(seconds=30))
    await hub.say("auto")
    assert _wait(hub) == pytest.approx(600, abs=0.5)
    for number in range(3):
        hub.clock.advance(10)
        hub.script.append(_refusal(seconds=30))
        _status, cut = await hub.say(f"person-{number}")
        assert _wait(hub) == pytest.approx(120, abs=0.5)
        assert cut.reset_at == datetime.fromisoformat(hub.saved().retry_at)
    hub.clock.advance(121)
    hub.script.append(_refusal(seconds=30))
    await hub.say("auto")
    assert _wait(hub) == pytest.approx(1200, abs=0.5)


async def test_a_crowd_that_is_refused_together_counts_once(hub):
    hub.script += [_refusal(seconds=30)] * 5
    hub.release.clear()
    crowd = [asyncio.create_task(hub.say(f"auto-{number}")) for number in range(5)]
    while len(hub.asked) < 5:
        await asyncio.sleep(0.01)
    hub.release.set()
    cuts = [cut for _status, cut in await asyncio.gather(*crowd)]
    assert _wait(hub) == pytest.approx(120, abs=0.5)
    assert {cut.reset_at for cut in cuts} == {datetime.fromisoformat(hub.saved().retry_at)}


async def test_who_comes_during_a_short_rest_is_held_and_does_not_rush_in_at_its_end(hub):
    """Each would wait inside its own request, whose window is as long as the rest, and all would go at once."""
    hub.script.append(_refusal(seconds=30))
    await hub.say("auto-first")
    for number in range(10):
        hub.clock.advance(11)
        status, cut = await hub.say(f"auto-{number}")
        assert status != 200 and cut.reset_at == datetime.fromisoformat(hub.saved().retry_at)
    assert hub.clock.delays == [] and len(hub.asked) == 1


async def test_the_last_minute_of_a_long_rest_is_waited_out_as_before(hub):
    reset = await hub.use_up(18000)
    hub.clock.advance(17950)
    assert (await hub.say("auto"))[0] == 200
    assert hub.clock.now() >= reset and len(hub.clock.delays) == 1


@pytest.mark.parametrize("hub", [[_team(), _team("src_second001", "Second")]], indirect=True)
async def test_with_a_second_source_the_first_is_not_knocked_at_every_two_minutes(hub):
    """Ordinary requests go on over the second one all night, and each that is due asks the first one before."""
    first, second = (source.id for source in hub.service.store.load().sources)

    class FirstIsUsedUp(list):
        def __bool__(self):
            return hub.asked[-1] == first

        def pop(self, _index):
            return _refusal(seconds=30)

    hub.script = FirstIsUsedUp()
    for _ in range(120):
        assert (await hub.say("auto"))[0] == 200
        hub.clock.advance(60)
    # At minute 0, 2, 7, 17, 37, 67 and 97.
    assert hub.asked.count(second) == 120 and hub.asked.count(first) == 7


async def test_a_restart_keeps_the_rest_and_does_not_start_at_two_minutes_again(hub):
    hub.script.append(_refusal(seconds=30))
    await hub.say("auto")
    hub.service.recovery = hub.clock.policy()
    assert not await _may_go(hub)
    for number in range(3):  # Who comes after the restart is held too, and does not wait inside its request.
        hub.clock.advance(20)
        assert (await hub.say(f"auto-{number}"))[0] != 200
    assert hub.clock.delays == [] and len(hub.asked) == 1
    hub.clock.advance(timedelta(minutes=2).total_seconds() - 59)
    hub.script.append(_refusal(seconds=30))
    await hub.say("auto")
    assert _wait(hub) == pytest.approx(300, abs=0.5)
