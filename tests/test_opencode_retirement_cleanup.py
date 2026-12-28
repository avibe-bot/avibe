"""Durable restored-owner footprint contracts at the production adapter boundary."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config.v2_sessions import SessionsStore
from core.processing_indicator import ProcessingIndicatorService
from modules.agents.opencode import agent as agent_mod
from modules.agents.opencode import caller_context
from modules.agents.opencode.agent import RESTORED_OWNER_CLEANUP
from modules.agents.opencode.poll_loop import OpenCodePollLoop
from modules.agents.opencode.server import OpenCodeGeneration
from modules.agents.opencode.v2_client import PROTOCOL_V2
from modules.sessions_facade import SessionsFacade
from tests.opencode_generation_fakes import FakeBinding
from tests.test_opencode_v2_recovery_f3_f6 import _make_poll, _retirement_identity


@pytest.fixture
def owner_footprints(tmp_path, monkeypatch):
    """Real poll/record/binding files, fake native HTTP and IM transports."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe"))
    monkeypatch.setattr(agent_mod, "other_runtimes_live_records", lambda: [])
    store = SessionsStore(tmp_path / "sessions.json")
    facade = SessionsFacade(store)
    old_poll = _make_poll(generation_id="original", attempt_id="atm_" + "aa" * 16)
    next_poll = _make_poll(
        opencode_session_id="oc-next", base_session_id="ses-next", generation_id="next",
        attempt_id="atm_" + "bb" * 16, logical_turn_id="turn-next",
    )
    for poll, reaction in ((old_poll, "old-ack"), (next_poll, "next-ack")):
        poll.processing_indicator.update({
            "opencode_protocol": PROTOCOL_V2,
            "platform": "slack",
            "ack_reaction_message_id": reaction,
            "ack_reaction_emoji": "eyes",
        })
        store.add_active_poll(poll)

    path = tmp_path / "original-adopted" / "caller-context.json"
    old_poll.processing_indicator["opencode_caller_context_path"] = str(path)
    store.add_active_poll(old_poll)
    next_path = tmp_path / "adopted" / "caller-context.json"
    steer_id = "atm_" + "cc" * 16
    inbox = {
        "old-start": old_poll.processing_indicator["delivery_start_attempt_id"],
        "old-steer": steer_id,
        "next-start": next_poll.processing_indicator["delivery_start_attempt_id"],
    }
    ack = {"old-ack", "next-ack"}
    events = []

    def make_server(generation_id, session_id, binding_path):
        generation = OpenCodeGeneration(
            generation_id=generation_id, pid=4_200_001, port=19001,
            spec_digest="test", process_created_at=1.0, protocol=PROTOCOL_V2,
            auth_secret="test", caller_context_path=str(binding_path),
            active_run_sessions=[session_id],
        )
        generation.write_record()
        caller_context.bind_session(
            session_id, {}, base_env={}, working_dir=tmp_path, tool_env={"PATH": "/test"},
            binding_token=f"token-{generation_id}", generation_id=generation_id,
            path=binding_path,
        )
        return generation

    original = make_server("original", old_poll.opencode_session_id, path)
    successor = make_server("next", next_poll.opencode_session_id, next_path)
    # Both endpoints see the same underlying inbox; cancellation is by exact
    # attempt, never by the session's entire list of pending work.
    async def list_pending(_sid, _directory):
        events.append("inbox-list")
        return [{"id": iid, "payload": {"metadata": {"avibeAttempt": aid}}} for iid, aid in inbox.items()]

    async def cancel_pending(_sid, _directory, iid):
        events.append(f"inbox-cancel:{iid}")
        inbox.pop(iid)
        return True

    async def remove_reaction(_context, message_id, _emoji):
        events.append("ack")
        ack.discard(message_id)
        return True

    for generation in (original, successor):
        generation.list_pending_inbox_items = AsyncMock(side_effect=list_pending)
        generation.cancel_pending_inbox_item = AsyncMock(side_effect=cancel_pending)
        generation.wait_for_migration = AsyncMock()
        generation.get_session_status = AsyncMock(return_value={"type": "idle"})

    agent = agent_mod.OpenCodeAgent.__new__(agent_mod.OpenCodeAgent)
    agent.name = "opencode"
    agent.sessions = facade
    agent._active_requests = {}
    agent._steering_states = {}
    agent._polls_awaiting_restore = set()
    agent._pending_poll_deletes = {}
    agent._session_manager = SimpleNamespace(get_session_lock=lambda _: asyncio.Lock())
    agent._ensure_adopted = AsyncMock()
    agent.controller = SimpleNamespace(
        config=SimpleNamespace(language="en"),
        session_turns=SimpleNamespace(
            turn_inbox_attempt_ids_async=AsyncMock(return_value={steer_id}),
            read_turn_status_async=AsyncMock(return_value=("active", None)),
            fail_restored_backend_turn_async=AsyncMock(return_value=True),
        ),
        im_client=SimpleNamespace(remove_reaction=AsyncMock(side_effect=remove_reaction)),
    )
    agent.controller.processing_indicator = ProcessingIndicatorService(agent.controller)
    agent._poll_loop = OpenCodePollLoop(agent)
    runtime = SimpleNamespace(
        retirement_generation=lambda _: ("live", original),
        current=lambda: successor,
        bind=AsyncMock(side_effect=FakeBinding),
    )

    def forget_original():
        original.active_run_sessions.clear()
        original.record_path.unlink()

    async def force_stop(generation_id, session_id, *, before_force_stop):
        assert (generation_id, session_id) == ("original", old_poll.opencode_session_id)
        assert await before_force_stop()
        forget_original()
        return True

    runtime.force_stop_exclusive = AsyncMock(side_effect=force_stop)
    agent._runtime = runtime
    checkpoint = _retirement_identity(old_poll, agent, roundtrip_path=tmp_path / "checkpoint.sqlite")

    def bindings(file: Path):
        return json.loads(file.read_text())["sessions"]

    def record_has(generation, sid):
        return (
            generation.record_path.exists()
            and sid in json.loads(generation.record_path.read_text())["active_run_sessions"]
        )

    # Each registered production step requires an observable footprint and an
    # independent successor assertion. Extending the registry without defining
    # how a new resource is checked fails the parametrized contract.
    old_present = {
        "inbox": lambda: bool({"old-start", "old-steer"} & inbox.keys()),
        "ack": lambda: "old-ack" in ack,
        "caller_binding": lambda: old_poll.opencode_session_id in bindings(path),
        "run_marker": lambda: (
            old_poll.opencode_session_id in original.active_run_sessions
            or record_has(original, old_poll.opencode_session_id)
        ),
        "poll": lambda: facade.get_active_poll(old_poll.opencode_session_id) is not None,
    }
    next_present = {
        "inbox": lambda: "next-start" in inbox,
        "ack": lambda: "next-ack" in ack,
        "caller_binding": lambda: next_poll.opencode_session_id in bindings(next_path),
        "run_marker": lambda: (
            next_poll.opencode_session_id in successor.active_run_sessions
            and record_has(successor, next_poll.opencode_session_id)
        ),
        "poll": lambda: facade.get_active_poll(next_poll.opencode_session_id) is not None,
    }
    try:
        yield SimpleNamespace(
            agent=agent, store=store, facade=facade, original=original, successor=successor,
            old_poll=old_poll, next_poll=next_poll, checkpoint=checkpoint, runtime=runtime,
            forget_original=forget_original, old_present=old_present, next_present=next_present,
            binding_path=path, next_path=next_path, inbox=inbox, ack=ack, events=events,
        )
    finally:
        store.close()


@pytest.mark.parametrize("route", ["live", "gone", "force-stop", "normal-dead-settle"])
@pytest.mark.parametrize("kind", RESTORED_OWNER_CLEANUP)
async def test_registered_owner_footprint_is_cleaned_and_successor_is_preserved(owner_footprints, route, kind):
    """MESSAGE-DELIVERY-354: every route uses the same complete teardown."""
    h = owner_footprints
    assert h.old_present[kind]()
    assert h.next_present[kind]()
    if route in {"gone", "normal-dead-settle"}:
        h.forget_original()
        h.runtime.retirement_generation = lambda _: ("gone", None)
    elif route == "force-stop":
        h.original.get_session_status.return_value = {"type": "busy"}
    if route == "normal-dead-settle":
        await h.agent._settle_dead_restored_poll(
            h.old_poll, binding=FakeBinding(h.successor), server=h.successor,
            server_protocol=PROTOCOL_V2, logical_turn_id="turn_1",
            start_attempt_id=h.old_poll.processing_indicator["delivery_start_attempt_id"],
            reason="original_generation_lost",
        )
        h.agent.controller.session_turns.fail_restored_backend_turn_async.assert_awaited_once()
    else:
        result = await h.agent.confirm_persisted_restart_owner(
            h.checkpoint, allow_force_stop=route == "force-stop",
            before_force_stop=AsyncMock(return_value=True),
        )
        assert result.outcome == "retired", result
    assert not h.old_present[kind]()
    assert h.next_present[kind]()


@pytest.mark.parametrize("kind", RESTORED_OWNER_CLEANUP)
async def test_registered_cleanup_failure_preserves_retry_anchor_and_later_footprints(owner_footprints, monkeypatch, kind):
    """MESSAGE-DELIVERY-354: mandatory cleanup fails closed, IM ack is best effort."""
    h = owner_footprints

    def fail(*_args, **_kwargs):
        raise OSError(f"unreadable {kind}")

    failures = {
        "inbox": lambda: setattr(h.original.list_pending_inbox_items, "side_effect", fail),
        "ack": lambda: setattr(h.agent.controller.im_client.remove_reaction, "side_effect", fail),
        "caller_binding": lambda: monkeypatch.setattr(caller_context, "_write_bindings", fail),
        "run_marker": lambda: monkeypatch.setattr(h.original, "write_record", fail),
        "poll": lambda: monkeypatch.setattr(h.store._service, "delete_active_poll_if_owner", fail),
    }
    failures[kind]()
    result = await h.agent.confirm_persisted_restart_owner(h.checkpoint)
    assert result.outcome == ("retired" if kind == "ack" else "unknown"), result
    blocked = False
    for registered in RESTORED_OWNER_CLEANUP:
        if registered == kind:
            blocked = kind != "ack"
            assert h.old_present[registered]()
        else:
            assert h.old_present[registered]() == blocked
        assert h.next_present[registered]()


@pytest.mark.parametrize("case", ["attempt-read", "still-pending", "corrupt-binding", "no-v2-server"])
async def test_unreadable_or_unverified_owner_evidence_keeps_poll(owner_footprints, case):
    h = owner_footprints
    if case == "attempt-read":
        h.agent.controller.session_turns.turn_inbox_attempt_ids_async.side_effect = OSError("unreadable attempts")
    elif case == "still-pending":
        h.original.cancel_pending_inbox_item.side_effect = None
        h.original.cancel_pending_inbox_item.return_value = True
    elif case == "corrupt-binding":
        h.binding_path.write_text("not JSON")
    else:
        h.forget_original()
        h.runtime.retirement_generation = lambda _: ("gone", None)
        h.runtime.current = lambda: None
        h.agent._prepare_launch = AsyncMock(side_effect=OSError("no server"))
    result = await h.agent.confirm_persisted_restart_owner(h.checkpoint)
    assert result.outcome == "unknown", result
    assert h.old_present["poll"]()
    assert all(check() for check in h.next_present.values())
    if case != "corrupt-binding":
        assert h.old_present["ack"]()
        assert h.old_present["caller_binding"]()


async def test_force_stop_retry_cleans_the_original_adopted_binding_file(owner_footprints, monkeypatch):
    h = owner_footprints
    h.original.get_session_status.return_value = {"type": "busy"}
    write = caller_context._write_bindings

    def fail(*_args, **_kwargs):
        raise OSError("binding file temporarily unwritable")

    monkeypatch.setattr(caller_context, "_write_bindings", fail)
    claim = AsyncMock(return_value=True)
    first = await h.agent.confirm_persisted_restart_owner(
        h.checkpoint, allow_force_stop=True, before_force_stop=claim,
    )
    assert first.outcome == "unknown"
    assert not h.original.record_path.exists()
    assert h.old_present["caller_binding"]()
    assert h.old_present["poll"]()
    h.runtime.retirement_generation = lambda _: ("gone", None)
    monkeypatch.setattr(caller_context, "_write_bindings", write)

    second = await h.agent.confirm_persisted_restart_owner(h.checkpoint)
    assert second.outcome == "retired", second
    assert not any(check() for check in h.old_present.values())
    assert all(check() for check in h.next_present.values())
    claim.assert_awaited_once()


@pytest.mark.parametrize("other_generation", ["original", "next", None])
async def test_exact_binding_cleanup_preserves_other_session_and_new_generation(owner_footprints, other_generation):
    h = owner_footprints
    # A second session can share the caller file and generation, while a later
    # generation may replace the old session's entry with its own provenance.
    old_sid = h.old_poll.opencode_session_id
    caller_context.bind_session(
        "shared-session", {}, base_env={}, working_dir=h.binding_path.parent,
        tool_env={"PATH": "/test"}, generation_id="original", path=h.binding_path,
    )
    caller_context.bind_session(
        old_sid, {}, base_env={}, working_dir=h.binding_path.parent,
        tool_env={"PATH": "/test"}, generation_id=other_generation, path=h.binding_path,
    )
    before = json.loads(h.binding_path.read_text())["sessions"]
    result = await h.agent.confirm_persisted_restart_owner(h.checkpoint)
    assert result.outcome == "retired", result
    after = json.loads(h.binding_path.read_text())["sessions"]
    assert after["shared-session"] == before["shared-session"]
    if other_generation == "next":
        assert after[old_sid] == before[old_sid]
    else:
        assert old_sid not in after


async def test_exact_poll_cas_preserves_successor_published_during_teardown(owner_footprints, monkeypatch):
    h = owner_footprints
    old_sid = h.old_poll.opencode_session_id
    replacement = _make_poll(
        opencode_session_id=old_sid, base_session_id=h.old_poll.base_session_id,
        generation_id="next", attempt_id="atm_" + "dd" * 16, logical_turn_id="turn-replacement",
    )
    await h.successor.mark_run_active(old_sid)
    delete = h.store._service.delete_active_poll_if_owner

    def publish_then_delete(sid, expected_owner, **kwargs):
        h.store.add_active_poll(replacement)
        return delete(sid, expected_owner, **kwargs)

    monkeypatch.setattr(h.store._service, "delete_active_poll_if_owner", publish_then_delete)
    result = await h.agent.confirm_persisted_restart_owner(h.checkpoint)
    assert result.outcome == "unknown"
    assert h.facade.get_active_poll(old_sid).to_dict() == replacement.to_dict()
    assert old_sid in h.successor.active_run_sessions
    assert old_sid in json.loads(h.successor.record_path.read_text())["active_run_sessions"]
