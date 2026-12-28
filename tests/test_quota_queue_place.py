"""The three clocks of a quota wait: Session order, route fairness and visible acceptance."""

import pytest
from sqlalchemy import select, update

from storage import message_deliveries as store
from storage import quota_continuations as quota
from storage.models import message_deliveries, messages
from tests.test_quota_continuation import ROUTE, _cut
from tests.test_quota_route_distance import _seed, _try, policy_clock  # noqa: F401
from tests.test_session_delivery_fsm import _fsm_schema_template, _seed_session, managers  # noqa: F401

S = "place"


def _put(engine, text, at, *, person=False, priority="p3"):
    who = "user" if person else "harness"
    with engine.begin() as conn:
        return store.insert_delivery(
            conn, delivery_id=store.new_delivery_id(), session_id=S, priority=priority, state="queued", now=at,
            snapshot=store.message_snapshot(scope_id=None, session_id=S, platform="avibe", author=who, source=who,
                                            text=text, message_kind="original"),
            dispatch_text=text)


def _start_and_cut(gate, engine, row):
    turn = store.new_turn_id()
    with engine.begin() as conn:
        store.claim_start_batch(conn, turn_id=turn, session_id=S, backend=ROUTE[0], deliveries=[row], dispatch_text="x")
        assert store.bind_native_start(conn, turn, expected_version=store.get_turn(conn, turn)["version"],
                                       runtime_key="r", runtime_turn_id=turn, native_turn_id=turn)
        store.materialize_start_acceptance(conn, turn_id=turn, evidence={})
    _cut(gate, turn)


def _next(engine):
    with engine.connect() as conn:
        turn = store.active_turn(conn, S)  # the end of a Turn drains the queue at once
        head = store.get_delivery(conn, turn["initial_delivery_id"]) if turn else store.claimable_fifo_head(conn, S)
        return head and head["dispatch_text"]


def test_automatic_inputs_wait_behind_the_cut_work(managers):
    gate, _, engine, _, _ = managers
    _seed_session(engine, S)
    person = _put(engine, "person", "2026-12-23T09:00:00Z", person=True)
    _put(engine, "task", "2026-12-23T09:05:00Z")
    _start_and_cut(gate, engine, person)
    assert _next(engine) is None


@pytest.mark.parametrize("at", ["2026-12-23T09:00:00Z", "2026-12-23T09:00:00.000000Z"])
def test_two_tasks_of_the_same_second(managers, at):
    gate, _, engine, _, _ = managers
    _seed_session(engine, S)
    first = _put(engine, "task 1", at)
    second = _put(engine, "task 2", at)
    _start_and_cut(gate, engine, first)
    assert _next(engine) is None
    with engine.connect() as conn:
        owner = quota.pending(conn, S)
        assert owner["submitted_at"] < second["submitted_at"]
        assert store.is_session_outage_head(conn, owner)


def test_a_persons_message_that_jumped_an_older_queue(managers):
    gate, _, engine, _, _ = managers
    _seed_session(engine, S)
    _put(engine, "older harness input", "2026-12-23T08:55:00Z")
    person = _put(engine, "person", "2026-12-23T09:00:00Z", person=True, priority="p1")
    _start_and_cut(gate, engine, person)
    assert _next(engine) is None


def test_a_person_is_never_held(managers):
    gate, _, engine, _, _ = managers
    _seed_session(engine, S)
    first = _put(engine, "task", "2026-12-23T09:00:00Z")
    _put(engine, "person again", "2026-12-23T09:30:00Z", person=True)
    _start_and_cut(gate, engine, first)
    assert _next(engine) == "person again"


def test_the_route_takes_turns_between_sessions(managers, policy_clock):
    gate, _, engine, _, _ = managers
    _seed(engine, 3)
    with engine.begin() as conn:  # three requests of different age
        for i in range(3):
            row = quota.pending(conn, f"held-{i:02d}")
            conn.execute(update(message_deliveries).where(message_deliveries.c.id == row["id"])
                         .values(submitted_at=f"2026-12-23T0{i + 1}:00:00Z"))
    seen = []
    for minute in (5, 15, 35, 65):
        policy_clock[0] = minute
        turn = _try(gate, engine)
        with engine.connect() as conn:
            seen.append(store.get_turn(conn, turn)["session_id"])
        _cut(gate, turn)
    assert len(set(seen[:3])) == 3 and seen[3] == seen[0], seen


def test_the_page_shows_when_it_continued(managers, policy_clock):
    gate, _, engine, _, _ = managers
    _seed_session(engine, S)
    person = _put(engine, "person", "2026-12-23T01:00:00Z", person=True)
    _start_and_cut(gate, engine, person)
    policy_clock[0] = 5
    turn = _try(gate, engine)
    with engine.connect() as conn:
        initial = store.get_turn(conn, turn)["initial_delivery_id"]
        created = conn.scalar(select(messages.c.created_at).where(messages.c.id == initial))
    assert store._utc_instant(created) == store._utc_instant(store.turn_now_iso())
