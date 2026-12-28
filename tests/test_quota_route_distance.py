"""The quota cooldown is shared by a FIFO route, not multiplied by its waiters."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event

from storage import message_deliveries as store
from tests.backend_failure_retry_helpers import seed_failed_notice
from tests.test_quota_continuation import ROUTE, _cut, _evidence
from tests.test_session_delivery_fsm import _fsm_schema_template, _seed_session, managers  # noqa: F401


def _try(gate, engine):
    observed, _ = gate.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
    generation, candidates = gate._outage_candidates(ROUTE)
    assert candidates
    obs = next(item for item in observed if item.delivery_id == candidates[0]["id"])
    turn = gate._claim_outage_head(obs, generation)
    if turn:
        with engine.begin() as conn:
            assert store.bind_native_start(conn, turn, expected_version=store.get_turn(conn, turn)["version"],
                                           runtime_key="runtime", runtime_turn_id=turn, native_turn_id=turn)
            assert store.materialize_start_acceptance(conn, turn_id=turn, evidence={})
    return turn


@pytest.fixture
def policy_clock(monkeypatch):
    start = datetime.now(timezone.utc) + timedelta(seconds=1)
    clock = [0]
    monkeypatch.setattr(store, "turn_now_iso", lambda: (start + timedelta(minutes=clock[0])).isoformat())
    return clock


def _seed(engine, n):
    for i in range(n):
        sid = f"held-{i:02d}"
        _seed_session(engine, sid)
        with engine.begin() as conn:
            seed_failed_notice(conn, session_id=sid, evidence=_evidence())


def test_ten_waiters_share_one_backoff_across_reopen_and_one_success_releases_all(managers, policy_clock):
    gate, other, engine, other_engine, _ = managers
    _seed(engine, 10)
    attempts = []
    for minute in (4, 5, 10, 14, 15, 20, 34, 35, 40, 64, 65, 70, 94, 95, 100, 124, 125, 130, 154, 155, 160, 180):
        policy_clock[0] = minute
        if minute == 70:
            engine.dispose()
            gate, engine = other, other_engine
        turn = _try(gate, engine)
        if turn:
            attempts.append(minute)
            _cut(gate, turn)
    assert attempts == [5, 15, 35, 65, 95, 125, 155]
    policy_clock[0] = 185
    first = _try(gate, engine)
    assert first
    with engine.begin() as conn:
        assert store.record_outage_route_success(conn, ROUTE, store.turn_now_iso())
    turns = [first] + [_try(gate, engine) for _ in range(9)]
    assert all(turns) and len(set(turns)) == 10
    with engine.begin() as conn:
        for turn in turns:
            assert store.terminalize_turn(conn, turn, outcome="completed", settled_by="result", evidence_kind="terminal_result")["changed"]
        assert not store.outage_holds(conn, ROUTE)


@pytest.mark.parametrize("mode", ["clock_back", "other_failure", "reset", "verified", "person"])
def test_only_untimed_quota_trials_lengthen_distance(managers, policy_clock, mode):
    gate, _, engine, _, _ = managers
    _seed(engine, 2)
    policy_clock[0] = 5
    turn = _try(gate, engine)
    assert turn
    if mode == "other_failure":
        gate._terminalize_durable_turn(turn, "failed", settled_by="result", evidence_kind="terminal_result")
    elif mode == "reset":
        _cut(gate, turn, reset_at="2099-01-01T00:00:00Z")
    else:
        _cut(gate, turn)
        policy_clock[0] = 6
        assert not _try(gate, engine)
        if mode == "verified":
            with engine.begin() as conn:
                assert store.record_outage_route_success(conn, ROUTE, store.turn_now_iso())
        elif mode == "person":
            _seed_session(engine, "fresh")
            with engine.begin() as conn:
                seed_failed_notice(conn, session_id="fresh", evidence=_evidence())
    policy_clock[0] = -60 if mode == "clock_back" else 11
    assert _try(gate, engine)


def _deferred_route(gate, engine, policy_clock, monkeypatch, count):
    _seed(engine, count)
    policy_clock[0] = 5
    _cut(gate, _try(gate, engine))
    policy_clock[0] = 6
    gate.controller.model_hub_service = SimpleNamespace(route_eligible_for_held_trial=AsyncMock(return_value=True))
    monkeypatch.setattr(gate, "_outage_binding_matches", AsyncMock(return_value=True))
    monkeypatch.setattr(gate, "_start_persisted_turn", AsyncMock(return_value=True))


async def test_deferred_waiters_do_not_rewalk_the_route(managers, policy_clock, monkeypatch):
    gate, _, engine, _, _ = managers
    _deferred_route(gate, engine, policy_clock, monkeypatch, 31)
    observed, _ = gate.scan_runtime_delivery_recovery(limit=200, occupied=frozenset())
    heads = [o for o in observed if o.outage_route == ROUTE]
    assert len(heads) == 31
    statements = []

    def count(conn, cursor, sql, *args):
        statements.append(sql)

    event.listen(engine, "before_cursor_execute", count)
    try:
        for obs in heads:
            assert not await gate.recover_outage_head(obs)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert len(statements) <= 3 * len(heads)
    gate.controller.model_hub_service.route_eligible_for_held_trial.assert_not_awaited()
    gate._start_persisted_turn.assert_not_awaited()


async def test_deferred_quota_does_not_hold_another_outage_on_the_route(managers, policy_clock, monkeypatch):
    from storage.models import message_deliveries

    gate, _, engine, _, _ = managers
    _deferred_route(gate, engine, policy_clock, monkeypatch, 2)
    sid = "person"
    _seed_session(engine, sid)
    with engine.begin() as conn:
        row = store.insert_delivery(
            conn, delivery_id=store.new_delivery_id(), session_id=sid, priority="p3", state="queued",
            snapshot=store.message_snapshot(scope_id=None, session_id=sid, platform="avibe", author="user",
                                            source="user", text="my message", message_kind="original"),
            dispatch_text="my message",
        )
        store.park_outage_action_delivery(conn, row["id"], ROUTE, state="queued")
        conn.execute(message_deliveries.update().where(message_deliveries.c.id == row["id"]).values(
            submitted_at=store.turn_now_iso()))
        assert [store.is_quota_row(r) for r in store.outage_holds(conn, ROUTE)] == [True, True, False]
    observed, _ = gate.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
    obs = next(o for o in observed if o.delivery_id == row["id"])
    assert await gate.recover_outage_head(obs)
    with engine.connect() as conn:
        turn = store.active_turn(conn, sid)
        assert turn["initial_delivery_id"] == row["id"]
        gate._start_persisted_turn.assert_awaited_once_with(turn["id"], read_owner_off_loop=True)
