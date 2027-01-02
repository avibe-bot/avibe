"""A provider that is away ends no chat: it waits as for a used-up quota, and goes on by itself (HFR-519).

What counts as away is in tests/test_model_hub_quota_cut.py. Here: what becomes of the chat.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from core import message_mirror
from core.backend_failure_retry import RetryUnavailable, existing_retry, reserve_retry
from core.input_admission import InputEnvelope, InputProvenance, InputSender
from storage import (
    agent_events_service, message_deliveries as store, messages_service, quota_continuations as quota, quota_notices,
)
from storage.models import messages, session_turns
from tests import test_quota_episode as episodes
from tests.backend_failure_retry_helpers import seed_failed_notice
from tests.test_quota_continuation import ROUTE, _cut, _evidence
from tests.test_quota_episode import _fail, episode  # noqa: F401
from tests.test_quota_route_distance import _try, policy_clock  # noqa: F401
from tests.test_quota_wait_queue import queue  # noqa: F401
from tests.test_session_delivery_fsm import _fsm_schema_template, _seed_session, managers  # noqa: F401
from vibe.authorization import instance_owner_context

SID = "held"
WAITS = {"en": "Can't reach Fixture1. This goes on by itself when it's back.", "zh": "连不上 Fixture1，恢复以后自己接着做。"}
OVER = {"en": "Can't reach Fixture1.", "zh": "连不上 Fixture1。"}


def _seed(engine, *sids, **facts):
    for sid in sids:
        _seed_session(engine, sid)
        with engine.begin() as conn:
            seed_failed_notice(conn, session_id=sid, evidence=_evidence(away=True, **facts))


def _waits(engine, sid=SID):
    with engine.connect() as conn:
        return quota.pending(conn, sid) is not None


def test_ten_chats_share_one_try_that_comes_soon_at_first_and_ever_more_rarely(managers, policy_clock):
    gate, _, engine, _, _ = managers
    _seed(engine, *(f"held-{n:02d}" for n in range(10)))
    tries = []
    for minute in range(130):
        policy_clock[0] = minute
        if turn := _try(gate, engine):
            tries.append(minute)
            _cut(gate, turn, away=True)
    assert tries == [1, 3, 8, 18, 38, 68, 98, 128]


def test_a_used_up_quota_keeps_its_own_distances_after_an_outage(managers, policy_clock):
    gate, _, engine, _, _ = managers
    _seed(engine, SID)
    policy_clock[0] = 1
    _cut(gate, _try(gate, engine), away=True)  # Two minutes now.
    policy_clock[0] = 3
    _cut(gate, _try(gate, engine))  # Back, and refused for its quota.
    policy_clock[0] = 7
    assert not _try(gate, engine)
    policy_clock[0] = 8
    assert _try(gate, engine)


def test_a_quota_named_only_in_words_is_asked_ever_more_rarely(managers, policy_clock):
    """Its Source rests no longer than after a rate limit. Without distances it would be knocked at all day."""
    gate, _, engine, _, _ = managers
    _seed_session(engine, SID)
    named = {"reset_at": "2999-01-01T00:00:00+00:00", "paced": True}
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence(**named))
    tries = []
    for minute in range(100):
        policy_clock[0] = minute
        with engine.connect() as conn:
            spaced = store.quota_trial_deferred(conn, ROUTE)
        if not spaced and gate._outage_candidates(ROUTE)[1]:
            tries.append(minute)
            _cut(gate, _try(gate, engine), **named)
    assert tries == [5, 15, 35, 65, 95]


@pytest.mark.parametrize("silent", [False, True])  # In a chat app every failed try leaves the mark of a silent ending.
def test_a_chat_that_alone_fails_while_others_get_through_ends_as_before(managers, policy_clock, silent):
    gate, _, engine, _, _ = managers
    _seed(engine, SID)
    tries = 0
    while _waits(engine):
        policy_clock[0] += 31
        with engine.begin() as conn:
            assert store.record_outage_route_success(conn, ROUTE, store.turn_now_iso())
        turn = _try(gate, engine)
        if silent:
            with engine.begin() as conn:
                agent_events_service.append(conn, scope_id=None, session_id=SID, platform="slack", turn_id=turn,
                                            event_type="silent_terminal", text="")
        _cut(gate, turn, away=True)
        tries += 1
        assert tries < 20
    assert tries == 9


def test_it_waits_on_as_long_as_nobody_gets_through_and_as_long_as_it_gets_ahead(managers, policy_clock):
    gate, _, engine, _, _ = managers
    _seed(engine, SID)
    for number in range(30):
        policy_clock[0] += 31
        ahead = number % 2
        if ahead:  # Others get through, and so does this chat, for a while.
            with engine.begin() as conn:
                assert store.record_outage_route_success(conn, ROUTE, store.turn_now_iso())
        turn = _try(gate, engine)
        if ahead:
            with engine.begin() as conn:
                agent_events_service.append(conn, scope_id=None, session_id=SID, platform="avibe", turn_id=turn,
                                            event_type="tool_call", text="a step")
        _cut(gate, turn, away=True)
        assert _waits(engine)


def test_a_chat_that_alone_fails_keeps_its_own_distance_and_holds_up_nobody(managers, policy_clock):
    gate, _, engine, _, _ = managers
    _seed(engine, SID)
    tries = []
    for minute in range(70):
        policy_clock[0] = minute
        with engine.begin() as conn:  # All the time others get through.
            store.record_outage_route_success(conn, ROUTE, store.turn_now_iso())
        if gate._outage_candidates(ROUTE)[1]:
            tries.append(minute)
            _cut(gate, _try(gate, engine), away=True)
    assert tries == [0, 1, 3, 8, 18, 38, 68]


@pytest.mark.parametrize("silent", [False, True])
def test_the_hub_learns_when_the_work_of_a_try_last_failed_here(managers, policy_clock, silent):
    """HFR-519: whoever has been answered since then shows that the provider is not the reason."""
    gate, _, engine, _, _ = managers
    _seed(engine, SID)
    for _ in range(3):
        policy_clock[0] += 31
        turn = _try(gate, engine)
        if silent:  # In a chat app every failed try leaves the mark of a silent ending.
            with engine.begin() as conn:
                agent_events_service.append(conn, scope_id=None, session_id=SID, platform="slack", turn_id=turn,
                                            event_type="silent_terminal", text="")
        with engine.connect() as conn:
            last = quota.cuts(store.initial_deliveries_for_turn(conn, turn)[0])[-1]["at"]
        assert gate.failed_before(turn, *ROUTE) == datetime.fromisoformat(last.replace("Z", "+00:00"))
        assert gate.failed_before(turn, ROUTE[0], "another-model") is None
        _cut(gate, turn, away=True)
    policy_clock[0] += 31
    turn = _try(gate, engine)
    with engine.begin() as conn:
        agent_events_service.append(conn, scope_id=None, session_id=SID, platform="avibe", turn_id=turn,
                                    event_type="tool_call", text="a step")
    assert gate.failed_before(turn, *ROUTE) is None and gate.failed_before("no-such-turn", *ROUTE) is None


def test_a_wait_for_a_quota_is_no_failure_of_this_kind(managers, policy_clock):
    gate, _, engine, _, _ = managers
    _seed_session(engine, SID)
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
    policy_clock[0] = 6
    assert gate.failed_before(_try(gate, engine), *ROUTE) is None


def test_what_the_hub_calls_alone_ends_after_as_many_tries_and_holds_up_no_other_chat(managers, policy_clock):
    """Who gets through may work with another program: then the route itself never hears of a success."""
    gate, _, engine, _, _ = managers
    _seed(engine, SID, "other")
    policy_clock[0], tries = 1, 0
    while _waits(engine):
        turn = _try(gate, engine)
        with engine.connect() as conn:
            his = store.get_turn(conn, turn)["session_id"] == SID
        _cut(gate, turn, away=True, alone=his)
        tries += his
        if his and _waits(engine):  # The other one may try in the same moment.
            assert [row["session_id"] for row in gate._outage_candidates(ROUTE)[1]] == ["other"]
            with engine.connect() as conn:
                assert not store.quota_trial_deferred(conn, ROUTE)
        policy_clock[0] += 31
        assert tries < 20
    assert tries == 9


def test_what_a_route_remembers_of_an_earlier_outage_counts_for_nobody(managers, policy_clock):
    gate, _, engine, _, _ = managers
    _seed(engine, "earlier")
    with engine.begin() as conn:
        assert store.record_outage_route_success(conn, ROUTE, store.turn_now_iso())
    policy_clock[0] = 60
    _seed(engine, SID)
    with engine.connect() as conn:
        assert quota.cuts(quota.pending(conn, SID))[-1]["failed_beside_others"] == 0


def test_after_the_success_of_another_program_one_tries_and_whoever_fails_then_fails_alone(managers, policy_clock):
    gate, _, engine, _, _ = managers
    _seed(engine, "first", "second")
    for minute in (1, 3, 8):
        policy_clock[0] = minute
        _cut(gate, _try(gate, engine), away=True)
    policy_clock[0] = 9
    with engine.begin() as conn:
        assert store.quota_trial_deferred(conn, ROUTE) and list(store.spaced_outage_routes(conn)) == [ROUTE]
        store.forget_quota_distance(conn, ROUTE, others_got_through=True)
        assert not store.quota_trial_deferred(conn, ROUTE)
    turn = _try(gate, engine)
    with engine.connect() as conn:
        sid = store.get_turn(conn, turn)["session_id"]
        assert store.outage_trial_slots(conn, ROUTE, verified=False)  # The other one waits for this one's success.
    _cut(gate, turn, away=True)
    with engine.connect() as conn:
        waits = quota.pending(conn, sid)
        assert quota.cuts(waits)[-1]["failed_beside_others"] == 1 and quota.rests_alone(waits)
        assert store.quota_trial_deferred(conn, ROUTE)


def test_another_model_has_nothing_to_do_with_what_failed_on_the_old_one(managers, policy_clock):
    gate, _, engine, _, _ = managers
    _seed(engine, SID)
    other = (ROUTE[0], "another-model")
    for _ in range(6):
        policy_clock[0] += 31
        with engine.begin() as conn:
            store.record_outage_route_success(conn, ROUTE, store.turn_now_iso())
        _cut(gate, _try(gate, engine), away=True)
    assert not gate._outage_candidates(ROUTE)[1]
    gate._unpark_switched_outage_holds(SID, ROUTE, other)
    assert [row["session_id"] for row in gate._outage_candidates(other)[1]] == [SID]
    with engine.connect() as conn:
        row = quota.pending(conn, SID)
    assert quota.cuts(row)[-1]["failed_beside_others"] == 6 and not quota.rests_alone(row)


def test_the_chat_where_he_pressed_is_the_next_to_try(managers, policy_clock):
    gate, _, engine, _, _ = managers
    _seed(engine, "first", "second", "his")
    policy_clock[0] = 1
    _cut(gate, _try(gate, engine), away=True)
    policy_clock[0] = 2
    with engine.begin() as conn:
        quota.try_now(conn, quota.pending(conn, "his"))
    order = []
    for minute in (2, 3, 5, 10):
        policy_clock[0] = minute
        turn = _try(gate, engine)
        with engine.connect() as conn:
            order.append(store.get_turn(conn, turn)["session_id"])
        _cut(gate, turn, away=True)
    assert order == ["his", "second", "first", "his"]  # Once. Then it is one of them again.


def test_the_wait_knows_the_answer_that_broke_off_before_it(managers, policy_clock):
    """As the outage began an answer broke off, and its work was carried on by itself. That line has a Retry too."""
    gate, _, engine, _, _ = managers
    _seed_session(engine, SID)
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID)
        broken, = conn.execute(select(session_turns.c.id)).scalars()
        rows = store.deliveries_for_turn(conn, broken)
        carried = store.insert_delivery(
            conn, delivery_id=rows[0]["id"] + "~carry", session_id=SID, priority="p3", state="queued",
            snapshot=store.message_snapshot(scope_id=None, session_id=SID, platform="avibe", author="harness", source="harness",
                                            text="the work", message_kind="original"), dispatch_text="the work",
            history_event={"kind": store.TURN_CARRY_HISTORY_KIND, "source_turn_id": broken, "wait_for_input": False})
        second = store.new_turn_id()
        store.claim_start_batch(conn, turn_id=second, session_id=SID, backend=ROUTE[0], deliveries=[carried], dispatch_text="the work")
        store.bind_native_start(conn, second, expected_version=store.get_turn(conn, second)["version"], runtime_key="runtime",
                                runtime_turn_id=second, native_turn_id=second)
        store.materialize_start_acceptance(conn, turn_id=second, evidence={})
    _cut(gate, second, away=True)
    policy_clock[0] = 1
    third = _try(gate, engine)
    _cut(gate, third, away=True)
    with engine.connect() as conn:
        waits = quota.pending(conn, SID)
        assert quota.turns_behind(conn, waits) == {broken, second, third}
        line, = conn.execute(select(messages.c.id).where(messages.c.type == "notify", messages.c.session_id == SID,
                                                         messages.c.metadata_json.like(f"%{broken}%"))).scalars()
        assert existing_retry(conn, SID, line)["id"] == waits["id"]


def test_only_his_press_lifts_the_rest_and_no_other_change_of_the_session(managers, policy_clock):
    gate, _, engine, _, _ = managers
    _seed(engine, SID)
    with engine.connect() as conn:
        waits = quota.pending(conn, SID)
    assert quota.away_route(engine, waits["id"]) is None
    with engine.begin() as conn:
        quota.try_now(conn, waits)
    assert quota.away_route(engine, waits["id"]) == ROUTE


def test_a_clock_set_back_does_not_make_its_own_distance_longer(managers, policy_clock):
    gate, _, engine, _, _ = managers
    _seed(engine, SID)
    policy_clock[0] = 300
    with engine.begin() as conn:
        store.record_outage_route_success(conn, ROUTE, store.turn_now_iso())
    _cut(gate, _try(gate, engine), away=True)
    with engine.connect() as conn:
        waits = quota.pending(conn, SID)
    assert quota.rests_alone(waits)
    policy_clock[0] = 180
    assert not quota.rests_alone(waits)


@pytest.mark.parametrize("away", [True, False])
def test_his_press_tries_at_once_where_the_provider_is_away(managers, policy_clock, away):
    gate, _, engine, _, _ = managers
    _seed(engine, SID)
    policy_clock[0] = 1
    _cut(gate, _try(gate, engine), away=away)
    policy_clock[0] = 2
    assert not _try(gate, engine)
    with engine.begin() as conn:
        quota.try_now(conn, quota.pending(conn, SID))
    assert bool(_try(gate, engine)) is away


def test_the_model_is_told_what_happened_and_what_it_had_done():
    cut = {"at": "2026-12-25T00:00:00Z", "source_label": "Fixture", "reply": False, "tool_calls": 2, "tool_results": 2,
           "model_output_possible": True, "away": True}
    first, second = quota.fact(cut, datetime.now(timezone.utc)).model_text.splitlines()
    assert ": Fixture was not available, so it did not finish. Before the cut it had completed 2 tool calls. " in first
    assert "quota" not in first and second.startswith("The route is available again since ")


@pytest.mark.parametrize("language", ["en", "zh"])
def test_the_sentence_names_no_quota_and_no_time(language):
    cut = {"source_label": "Fixture1", "notice_language": language, "away": True, "reset_at": "2099-01-01T00:00:00Z"}
    reset = quota_notices.future_reset(cut)
    assert quota_notices.waiting_text(cut, reset) == WAITS[language]
    assert quota_notices.send_plain_text(cut) == OVER[language]


@pytest.fixture
def away(queue, monkeypatch, the_old_way):
    facts = episodes.QuotaCutFacts
    monkeypatch.setattr(episodes, "QuotaCutFacts", lambda *args: replace(facts(*args), away=True))
    monkeypatch.setattr(store, "quota_trial_deferred", lambda *args: False)
    queue.wait_text = WAITS["en"]
    return queue


def _press(queue, line=None):
    with queue.engine.begin() as conn:
        rows = messages_service.list_session_messages(conn, session_id=queue.sid, types=messages_service.TRANSCRIPT_TYPES,
                                                      authorization_context=instance_owner_context())["messages"]
        notice = [row for row in rows if row["type"] == "notify"][-1]
        return reserve_retry(
            conn, session_id=queue.sid, notice_id=line or notice["id"], authorization=instance_owner_context(),
            envelope=InputEnvelope(session_id=queue.sid, scope_id=None, sender=InputSender("user"), kind="user", text="Retry",
                                   dispatch_text="Retry", provenance=InputProvenance(source="failure_retry")))["id"]


async def test_every_press_finds_the_one_wait_and_adds_no_work(away):
    queue = away
    await queue.person()
    for _ in range(3):  # He presses, it is tried, it is still away, and he presses on the same line again.
        with queue.engine.connect() as conn:
            waits = quota.pending(conn, queue.sid)["id"]
        assert _press(queue) == waits
        await queue.recover()
        with pytest.raises(RetryUnavailable):
            _press(queue)  # While it is being tried.
        await queue.cut("quota_continuation")
    await queue.recover()
    await queue.reply("quota_continuation", "Plan ready")
    assert [text for kind, text in queue.chat() if kind == "result"] == ["Plan ready"]
    assert not _waits(queue.engine, queue.sid) and [kind for _, kind, _ in queue.turns] == ["person"] + ["quota_continuation"] * 4


async def test_a_press_on_an_older_line_finds_the_wait_too_and_an_error_adds_no_work(away, monkeypatch):
    queue = away
    await queue.person()
    await queue.recover()
    context = await asyncio.wait_for(queue.started.get(), 3)
    message_mirror.persist_agent_message(context, "output", "half of it", metadata={"turn_id": context.platform_specific["turn_token"]})
    await _fail(queue.gate, context, 1, wrote=True)  # It got ahead and broke off again, so there is a new line.
    with queue.engine.connect() as conn:
        waits = quota.pending(conn, queue.sid)["id"]
        rows = messages_service.list_session_messages(conn, session_id=queue.sid, types=messages_service.TRANSCRIPT_TYPES,
                                                      authorization_context=instance_owner_context())["messages"]
    lines = [row["id"] for row in rows if row["type"] == "notify"]
    assert len(lines) == 2 and [_press(queue, line) for line in lines] == [waits, waits]
    monkeypatch.setattr(quota, "turns_behind", Mock(side_effect=RuntimeError("busy")))
    with pytest.raises(RuntimeError):
        _press(queue, lines[0])
    assert _waits(queue.engine, queue.sid)


async def test_a_chat_goes_on_by_itself_and_says_once_that_it_waits(away):
    """HFR-519: cut by an outage, three tries that fail, and then its answer. One line, one piece of work."""
    queue = away
    await queue.person()
    for _ in range(3):  # It is still away, and nobody hears that again.
        await queue.recover()
        await queue.cut("quota_continuation")
    assert queue.chat() == [("user", "Write the plan"), ("notify", WAITS["en"])]
    await queue.recover()
    told = await queue.reply("quota_continuation", "Plan ready")
    assert "Fixture1 was not available" in told and "Write the plan" not in told
    assert [row for row in queue.chat() if row[0] != "harness"] == [
        ("user", "Write the plan"), ("notify", OVER["en"]), ("result", "Plan ready"),
    ]
    assert not _waits(queue.engine, queue.sid)
