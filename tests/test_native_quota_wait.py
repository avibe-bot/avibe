"""Native subscription resets belong to one wait, not a backend/model cooldown."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from modules.agents import native_quota
from modules.agents.model_hub import ModelHubLaunch, bind_launch
from storage import message_deliveries as store, quota_continuations as quota
from tests.backend_failure_retry_helpers import seed_failed_notice
from tests.test_quota_continuation import ROUTE, SID, _evidence, _observe
from tests.test_session_delivery_fsm import _fsm_schema_template, _seed_session, managers  # noqa: F401

NOW = datetime(2026, 12, 25, tzinfo=timezone.utc)


def _native(reset, channel="native_cli"):
    return _evidence(native_channel=channel, reset_at=reset, model_output_possible=True,
                     native_sign_in="salt:" + "a" * 64)


@pytest.mark.parametrize("reset", [None, "", "not-a-time", NOW.isoformat(), "2026-12-26T00:00:00",
                                    (NOW + timedelta(days=99)).isoformat()])
def test_time_must_still_be_valid_at_settlement(managers, monkeypatch, reset):
    _, _, engine, _, _ = managers
    monkeypatch.setattr(store, "turn_now_iso", NOW.isoformat)
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_native(reset))
        assert quota.pending(conn, SID) is None


@pytest.mark.parametrize("channel", ["direct", "native_cli"])
def test_restart_and_verified_recovery_do_not_spend_the_trial_early(managers, monkeypatch, channel):
    gate, restarted, engine, _, _ = managers
    reset = NOW + timedelta(hours=4)
    monkeypatch.setattr(store, "turn_now_iso", NOW.isoformat)
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_native(reset.isoformat(), channel))
        assert quota.pending(conn, SID)
        assert store.record_outage_route_success(conn, ROUTE, (NOW + timedelta(seconds=1)).isoformat())
    obs = _observe(gate)
    monkeypatch.setattr(store, "turn_now_iso", (reset + timedelta(seconds=59, microseconds=999999)).isoformat)
    generation, candidates = restarted._outage_candidates(ROUTE)
    assert not restarted._claim_outage_head(obs, generation)
    assert not candidates
    monkeypatch.setattr(store, "turn_now_iso", (reset + timedelta(minutes=1)).isoformat)
    assert restarted._claim_outage_head(obs, generation)
    assert not gate._claim_outage_head(obs, generation)


@pytest.mark.parametrize("change", ["model", "backend", "mode", "account", "unknown", "none"])
async def test_direct_rechecks_selection_and_actual_client_after_restart(managers, monkeypatch, change):
    gate, restarted, engine, _, _ = managers
    reset = NOW + timedelta(hours=4)
    monkeypatch.setattr(store, "turn_now_iso", NOW.isoformat)
    first = SimpleNamespace(platform_specific={"turn_token": "first-turn"})
    assert native_quota.admit(first, "first")
    sign_in = native_quota._digest(first._native_quota_account[1], "salt")
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence(native_channel="direct", source_id=None,
                           reset_at=reset.isoformat(), native_sign_in=sign_in, model_output_possible=True))
    obs = _observe(gate)
    monkeypatch.setattr(store, "turn_now_iso", (reset + timedelta(minutes=1)).isoformat)
    choice = {"backend": ("claude", ROUTE[1]), "model": ("codex", "other")}.get(change, ROUTE)
    restarted.controller.scheduled_task_service = SimpleNamespace(_failure_notice_route=lambda sid: choice)
    restarted.controller.model_hub_runtime = SimpleNamespace(turn_mode=lambda backend: "hub" if change == "mode" else "direct")
    launches = []

    async def launch(sid, context, text, **kwargs):
        bind_launch(context, ModelHubLaunch("codex", "direct", ROUTE[1], ROUTE[1], ROUTE[1]))
        actual = {"account": "second", "unknown": None}.get(change, "first")
        launches.append(native_quota.admit(context, actual))

    monkeypatch.setattr(restarted, "_run", launch)
    await restarted.recover_outage_head(obs)
    assert launches == ([] if change in ("backend", "model", "mode") else [change == "none"])
    if not launches:
        with engine.connect() as conn:
            assert quota.pending(conn, SID) is None
            assert store.get_delivery(conn, obs.delivery_id)["state"] == "retired"


async def test_native_hub_switch_uses_the_selected_managed_route_only_after_reset(managers, monkeypatch):
    gate, restarted, engine, _, _ = managers
    reset = NOW + timedelta(hours=1)
    monkeypatch.setattr(store, "turn_now_iso", NOW.isoformat)
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_native(reset.isoformat()))
    old = _observe(gate)
    other = ("codex", "next")
    restarted.controller.scheduled_task_service = SimpleNamespace(_failure_notice_route=lambda sid: other)
    restarted.controller.model_hub_runtime = SimpleNamespace(turn_mode=lambda backend: "hub")
    monkeypatch.setattr(restarted, "_outage_binding_matches", AsyncMock(return_value=False))
    monkeypatch.setattr(quota, "selected_route", AsyncMock(return_value=other))
    assert not await restarted.recover_outage_head(old)
    assert _observe(gate).outage_route == ROUTE
    monkeypatch.setattr(store, "turn_now_iso", (reset + timedelta(minutes=1)).isoformat)
    assert not await restarted.recover_outage_head(old)
    new = _observe(gate)
    assert new.outage_route == other and new.delivery_id == old.delivery_id
    assert not restarted._claim_outage_head(old, gate._outage_candidates(ROUTE)[0])
    assert gate._claim_outage_head(new, gate._outage_candidates(other)[0])


@pytest.mark.parametrize("channel", ["direct", "native_cli"])
@pytest.mark.parametrize("count", [2, 5])
def test_same_reset_serializes_starts_not_whole_conversations(managers, monkeypatch, count, channel):
    gate, other, engine, _, _ = managers
    monkeypatch.setattr(store, "turn_now_iso", NOW.isoformat)
    reset = NOW + timedelta(hours=1)
    for i in range(count):
        sid = f"waiting-{i}"
        _seed_session(engine, sid)
        with engine.begin() as conn:
            seed_failed_notice(conn, session_id=sid, evidence=_native(reset.isoformat(), channel))
    monkeypatch.setattr(store, "turn_now_iso", (reset + timedelta(minutes=1)).isoformat)
    observed, _ = gate.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
    indexed = {o.delivery_id: o for o in observed}
    generation, candidates = gate._outage_candidates(ROUTE)
    assert len(candidates) == count
    for i, row in enumerate(candidates):
        obs = indexed[row["id"]]
        trial = gate._claim_outage_head(obs, generation)
        assert trial and not other._claim_outage_head(obs, generation)
        if i + 1 < count:
            assert not other._claim_outage_head(indexed[candidates[i + 1]["id"]], generation)
        with engine.begin() as conn:
            assert store.bind_native_start(conn, trial, expected_version=store.get_turn(conn, trial)["version"],
                                           runtime_key=trial, runtime_turn_id=trial, native_turn_id=trial)
            assert store.materialize_start_acceptance(conn, turn_id=trial, evidence={"kind": "fixture"})
        assert not other._claim_outage_head(obs, generation)
    with engine.connect() as conn:
        assert all(store.active_turn(conn, o.session_id)["state"] == "active" for o in indexed.values())


async def test_sleeping_older_session_does_not_block_due_one_or_inherit_managed_spacing(managers, monkeypatch):
    gate, _, engine, _, _ = managers
    _seed_session(engine, "second")
    _seed_session(engine, "managed")
    for i, (sid, delay) in enumerate(((SID, 3600), ("second", 3), ("managed", None))):
        monkeypatch.setattr(store, "turn_now_iso", (NOW + timedelta(seconds=i)).isoformat)
        with engine.begin() as conn:
            evidence = _native((NOW + timedelta(seconds=delay)).isoformat()) if delay else _evidence()
            seed_failed_notice(conn, session_id=sid, evidence=evidence)
    observed, _ = gate.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
    indexed = {o.session_id: o for o in observed}
    gate.controller.scheduled_task_service = SimpleNamespace(_failure_notice_route=lambda sid: ROUTE)
    gate.controller.model_hub_runtime = SimpleNamespace(turn_mode=lambda backend: "hub")
    gate.controller.model_hub_service = SimpleNamespace(route_eligible_for_held_trial=AsyncMock(return_value=True))
    monkeypatch.setattr(gate, "_outage_binding_matches", AsyncMock(return_value=True))
    monkeypatch.setattr(gate, "_start_persisted_turn", AsyncMock(return_value=True))
    monkeypatch.setattr(store, "turn_now_iso", (NOW + timedelta(seconds=64)).isoformat)
    with engine.connect() as conn:
        assert store.quota_trial_deferred(conn, ROUTE)
    assert not await gate.recover_outage_head(indexed[SID])
    assert not await gate.recover_outage_head(indexed["managed"])
    assert await gate.recover_outage_head(indexed["second"])
