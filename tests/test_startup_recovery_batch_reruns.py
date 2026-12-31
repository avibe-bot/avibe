"""Proof tests for batched startup recovery, dispatch gating, isolation, and Vibey tail probe."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select, update

from core.agent_core.messages import AssistantMessage, Origin, ToolCallBlock, ToolResultMessage, UserMessage, text
from core.agent_core.tools.base import JobStatus
from core.agent_output import TurnEnd, TurnOutcome, emit_output
from core.message_output import terminal_output_for
from modules.agents.vibey import VibeyAgent
from modules.agents.vibey.tools import ToolSuite
from storage import agent_transcript, message_deliveries as deliveries
from storage.models import agent_sessions, message_deliveries as deliveries_table
from storage.settings_service import upsert_scope
from tests.agent_core.fakes import FakeJobHost
from tests.test_model_hub_needs_person_launch import _Chat
from tests.test_model_hub_vibey_consumer import _vibey_service
from tests.test_opencode_v2_recovery_f3_f6 import _human_message
from tests.test_vibey_agent import NOW, SESSION, _insert_session, engine, session  # noqa: F401


def _claim_vibey_start(conn, session_turns, session_id: str, turn_id: str, delivery_id: str, text_body: str, *, workdir: str):
    delivery = deliveries.insert_delivery(
        conn,
        delivery_id=delivery_id,
        session_id=session_id,
        priority="p3",
        state="queued",
        snapshot=_human_message(session_id, text_body, None),
        dispatch_text=text_body,
    )
    owner = SimpleNamespace(
        session_id=session_id,
        backend="vibey",
        session_anchor=session_id,
        workdir=workdir,
        admitted=True,
        identity=None,
    )
    assert session_turns._claim_start_batch(
        conn,
        owner=owner,
        turn_id=turn_id,
        session_id=session_id,
        backend="vibey",
        deliveries=[delivery],
        dispatch_text=text_body,
    ) is not None


def _seed_active_vibey_turns(engine, tmp_path: Path, count: int) -> list[tuple[str, str]]:
    """Seed ``count`` interrupted active Vibey Turns ready for startup auto-resume."""
    pairs: list[tuple[str, str]] = []
    chat = _Chat(engine, tmp_path, _vibey_service(tmp_path, []))
    try:
        with engine.begin() as conn:
            scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_batch", now=NOW)
            for idx in range(count):
                sid = f"ses_batch_{idx:02d}"
                tid = f"trn_batch_{idx:02d}"
                mid = f"msg_batch_{idx:02d}"
                _insert_session(conn, sid, scope_id)
                conn.execute(update(agent_sessions).where(agent_sessions.c.id == sid).values(workdir=str(tmp_path)))
                _claim_vibey_start(conn, chat.turns, sid, tid, mid, f"work {idx}", workdir=str(tmp_path))
                turn = deliveries.get_turn(conn, tid)
                assert turn is not None
                bound = deliveries.bind_native_start(
                    conn,
                    tid,
                    expected_version=int(turn["version"]),
                    runtime_key="vibey:dead-process",
                    runtime_turn_id=f"rt_{idx:02d}",
                    native_turn_id=f"nat_{idx:02d}",
                    execution={"agent_name": "vibey"},
                )
                assert bound is not None
                assert deliveries.materialize_start_acceptance(conn, turn_id=tid, evidence={"kind": "native_start"})
                pairs.append((sid, tid))
    finally:
        asyncio.run(chat.gateway.close())
    return pairs


def _install_fake_dispatch(chat: _Chat, dispatched: list[tuple[str, str]], done_event: asyncio.Event | None = None, expected: int = 0):
    controller = chat.controller

    async def handle(context, _body, **_kwargs):
        sid = str(context.channel_id or context.platform_specific.get("session_id") or "")
        tid = str(context.platform_specific.get("turn_token") or "")
        dispatched.append((sid, tid))
        await emit_output(
            controller,
            context,
            TurnEnd(outcome=TurnOutcome.DONE, silent=True, output=terminal_output_for(context)),
        )
        if done_event is not None and len(dispatched) >= expected:
            done_event.set()

    controller.message_handler = SimpleNamespace(handle_user_message=handle, handle_scheduled_message=handle)


def test_killed_between_rotation_and_ready_recovers_every_session_once(tmp_path: Path):
    """Real OS SIGKILL between turning round all Sessions and reaching ready:
    process 1 runs zero dispatches; process 2 runs every interrupted Session once,
    none twice, none forgotten."""
    from storage.db import create_sqlite_engine
    from storage.migrations import run_migrations

    db_path = tmp_path / "kill_between_rotate_ready.sqlite"
    run_migrations(db_path)
    eng = create_sqlite_engine(db_path)
    try:
        pairs = _seed_active_vibey_turns(eng, tmp_path, 8)
    finally:
        eng.dispose()

    ledger_p1 = tmp_path / "p1_dispatches.jsonl"
    ledger_p2 = tmp_path / "p2_dispatches.jsonl"
    worker = tmp_path / "startup_worker.py"
    worker.write_text(
        """
import asyncio, json, sys
from pathlib import Path
from types import SimpleNamespace
from core.agent_output import TurnEnd, TurnOutcome, emit_output
from core.message_output import terminal_output_for
from storage.db import create_sqlite_engine
from tests.test_model_hub_needs_person_launch import _Chat
from tests.test_model_hub_vibey_consumer import _vibey_service

db_path = Path(sys.argv[1])
mode = sys.argv[2]
ledger = Path(sys.argv[3])
expected = int(sys.argv[4])

async def main():
    eng = create_sqlite_engine(db_path)
    chat = _Chat(eng, db_path.parent, _vibey_service(db_path.parent, []))
    done = asyncio.Event()
    seen = []

    async def handle(context, _body, **_kwargs):
        sid = str(context.channel_id or context.platform_specific.get("session_id") or "")
        tid = str(context.platform_specific.get("turn_token") or "")
        with ledger.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps([sid, tid]) + "\\n")
            fh.flush()
        seen.append((sid, tid))
        await emit_output(
            chat.controller,
            context,
            TurnEnd(outcome=TurnOutcome.DONE, silent=True, output=terminal_output_for(context)),
        )
        if len(seen) >= expected:
            done.set()

    chat.controller.message_handler = SimpleNamespace(handle_user_message=handle, handle_scheduled_message=handle)
    chat.turns.hold_startup_dispatches()
    recovered = await chat.turns.recover_durable_delivery_state(service_restart=True)
    assert len(recovered) == expected, f"expected {expected} recovered, got {len(recovered)}"
    if mode == "kill_before_ready":
        print("ALL_TURNED_ROUND", flush=True)
        await asyncio.sleep(30)
    else:
        # Release at ready and wait until every session finishes dispatching.
        chat.turns.release_startup_dispatches()
        await asyncio.wait_for(done.wait(), timeout=15.0)
        for turn in list(chat.turns.in_flight.values()):
            await asyncio.wait_for(turn.task, timeout=10.0)
    await chat.gateway.close()
    eng.dispose()

asyncio.run(main())
""".lstrip(),
        encoding="utf-8",
    )

    repo_root = str(Path(__file__).resolve().parents[1])
    env = {**os.environ, "PYTHONPATH": repo_root}

    # Process 1: turns round all 8 Sessions, holds gate before ready, then gets SIGKILLed.
    p1 = subprocess.Popen(
        [sys.executable, str(worker), str(db_path), "kill_before_ready", str(ledger_p1), str(len(pairs))],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert p1.stdout is not None
        line = p1.stdout.readline().strip()
        assert line == "ALL_TURNED_ROUND", f"unexpected p1 stdout={line!r} stderr={p1.stderr.read() if p1.stderr else ''}"
        os.kill(p1.pid, signal.SIGKILL)
        p1.wait(timeout=10)
    finally:
        if p1.poll() is None:
            p1.kill()
            p1.wait(timeout=5)
    assert not ledger_p1.exists() or ledger_p1.read_text(encoding="utf-8").strip() == ""

    # Process 2: starts fresh on the same DB, turns round, reaches ready, releases gate.
    p2 = subprocess.run(
        [sys.executable, str(worker), str(db_path), "run_to_ready", str(ledger_p2), str(len(pairs))],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        check=False,
    )
    assert p2.returncode == 0, f"p2 failed rc={p2.returncode} stdout={p2.stdout} stderr={p2.stderr}"
    records = [tuple(json.loads(ln)) for ln in ledger_p2.read_text(encoding="utf-8").splitlines() if ln.strip()]
    counts = Counter(records)
    assert counts == {pair: 1 for pair in pairs}


@pytest.mark.parametrize(
    "failure_phase",
    ["loop1_missing_delivery", "loop1_transient_reconcile_error", "loop2_recover_raises"],
)
def test_one_failing_session_does_not_hold_back_other_31_sessions(engine, tmp_path: Path, monkeypatch, failure_phase: str):  # noqa: F811
    """One Session whose recovery fails must never abort or hold back the other 31,
    and transient Loop 1 / Loop 2 failures schedule a per-Session retry that recovers it."""
    pairs = _seed_active_vibey_turns(engine, tmp_path, 32)
    broken_sid, broken_tid = pairs[5]
    healthy_pairs = [pair for pair in pairs if pair[0] != broken_sid]

    if failure_phase == "loop1_missing_delivery":
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
            conn.execute(delete(deliveries_table).where(deliveries_table.c.turn_id == broken_tid))
            conn.exec_driver_sql("PRAGMA foreign_keys = ON")

    async def scenario():
        chat = _Chat(engine, tmp_path, _vibey_service(tmp_path, []))
        dispatched: list[tuple[str, str]] = []
        done = asyncio.Event()
        all_32_done = asyncio.Event()
        orig_install = _install_fake_dispatch

        def install_with_32():
            orig_install(chat, dispatched, done_event=done, expected=len(healthy_pairs))
            orig_handle = chat.controller.message_handler.handle_user_message

            async def wrapped(context, body, *, lifecycle_snapshot=None):
                await orig_handle(context, body, lifecycle_snapshot=lifecycle_snapshot)
                if len(dispatched) >= len(pairs):
                    all_32_done.set()

            chat.controller.message_handler = SimpleNamespace(
                handle_user_message=wrapped,
                handle_scheduled_message=wrapped,
            )

        install_with_32()

        if failure_phase == "loop1_transient_reconcile_error":
            from storage import browser_handover_receipts

            orig_reconcile = browser_handover_receipts.reconcile
            failed_once = {"done": False}

            def flaky_reconcile(turn_id, *, engine=None):
                if turn_id == broken_tid and not failed_once["done"]:
                    failed_once["done"] = True
                    raise RuntimeError("injected transient sqlite busy in reconcile")
                return orig_reconcile(turn_id, engine=engine)

            monkeypatch.setattr(browser_handover_receipts, "reconcile", flaky_reconcile)
        elif failure_phase == "loop2_recover_raises":
            orig = chat.turns._recover_restart_cut_turn

            async def flaky(turn_id: str, attempt_id: str, **kwargs):
                if turn_id == broken_tid:
                    raise RuntimeError("injected per-session recovery fault")
                return await orig(turn_id, attempt_id, **kwargs)

            monkeypatch.setattr(chat.turns, "_recover_restart_cut_turn", flaky)

        chat.turns.hold_startup_dispatches()
        recovered = await chat.turns.recover_durable_delivery_state(service_restart=True)
        # While startup gate is held, zero runners have dispatched yet, while all 31 healthy
        # Sessions are already projected 'running' in a single batch.
        await asyncio.sleep(0.05)
        assert dispatched == []
        assert set(recovered) == {sid for sid, _ in healthy_pairs}
        with engine.connect() as conn:
            statuses = dict(
                conn.execute(
                    select(agent_sessions.c.id, agent_sessions.c.agent_status).where(
                        agent_sessions.c.id.in_([sid for sid, _ in healthy_pairs])
                    )
                ).all()
            )
        assert all(st == "running" for st in statuses.values())
        assert broken_sid in chat.turns._restart_recovery_retries

        # Release at ready: all 31 healthy Sessions go on once and complete.
        chat.turns.release_startup_dispatches()
        await asyncio.wait_for(done.wait(), timeout=15.0)
        if failure_phase == "loop1_transient_reconcile_error":
            # Wake the scheduled per-Session retry and verify the 32nd Session recovers cleanly.
            wake_entry = chat.turns._restart_recovery_wakes.get(broken_sid)
            assert wake_entry is not None
            wake_entry[1].set()
            await asyncio.wait_for(all_32_done.wait(), timeout=15.0)
        for task in list(chat.turns._restart_recovery_retries.values()):
            task.cancel()
        await asyncio.gather(*chat.turns._restart_recovery_retries.values(), return_exceptions=True)
        for turn in list(chat.turns.in_flight.values()):
            await asyncio.wait_for(turn.task, timeout=10.0)
        await chat.gateway.close()
        return dispatched

    dispatched = asyncio.run(scenario())
    expected_pairs = pairs if failure_phase == "loop1_transient_reconcile_error" else healthy_pairs
    assert Counter(dispatched) == {pair: 1 for pair in expected_pairs}


def test_stop_and_shutdown_while_held_at_startup_gate(engine, tmp_path: Path):  # noqa: F811
    """A Stop during the startup gate cancels cleanly; shutdown before ready leaves Turns active."""
    pairs = _seed_active_vibey_turns(engine, tmp_path, 2)
    stop_sid, stop_tid = pairs[0]
    keep_sid, keep_tid = pairs[1]

    async def scenario():
        chat = _Chat(engine, tmp_path, _vibey_service(tmp_path, []))
        dispatched: list[tuple[str, str]] = []
        _install_fake_dispatch(chat, dispatched)
        chat.turns.hold_startup_dispatches()
        recovered = await chat.turns.recover_durable_delivery_state(service_restart=True)
        assert set(recovered) == {stop_sid, keep_sid}

        # Cleanup can remove either runner from in_flight before we join it.
        stopped_task = chat.turns.in_flight[stop_sid].task
        kept_task = chat.turns.in_flight[keep_sid].task
        res = await chat.turns.cancel(stop_sid, person_stop=True)
        assert res["ok"] is True

        # Abort startup before ready: ses_01 exits cleanly without dispatching or failing its Turn.
        chat.controller.shutdown_requested = True
        chat.turns.release_startup_dispatches()
        _, pending = await asyncio.wait({stopped_task, kept_task}, timeout=5.0)
        assert not pending
        if not stopped_task.cancelled():
            stopped_task.result()
        kept_task.result()
        await chat.gateway.close()
        return dispatched

    dispatched = asyncio.run(scenario())
    assert dispatched == []
    with engine.connect() as conn:
        stopped_turn = deliveries.get_turn(conn, stop_tid)
        kept_turn = deliveries.get_turn(conn, keep_tid)
    assert stopped_turn is not None and stopped_turn["state"] == "terminal"
    assert stopped_turn["terminal_outcome"] == "canceled"
    assert kept_turn is not None and kept_turn["state"] == "active"


def test_shutdown_before_first_runner_tick_skips_dispatch_and_keeps_turn_active(engine, tmp_path: Path):  # noqa: F811
    """Even when shutdown releases the startup gate synchronously before a newly
    created recovery runner gets its first event-loop turn, it must not dispatch."""
    pairs = _seed_active_vibey_turns(engine, tmp_path, 1)
    keep_sid, keep_tid = pairs[0]

    async def scenario():
        chat = _Chat(engine, tmp_path, _vibey_service(tmp_path, []))
        dispatched: list[tuple[str, str]] = []
        _install_fake_dispatch(chat, dispatched)
        chat.turns.hold_startup_dispatches()
        recovered = await chat.turns.recover_durable_delivery_state(service_restart=True)
        assert recovered == [keep_sid]
        # No asyncio.sleep / yield between task creation and shutdown release:
        # runner has not entered startup_gate.wait() yet when gate.set() runs.
        chat.turns._shutting_down = True
        chat.turns.release_startup_dispatches()
        for turn in list(chat.turns.in_flight.values()):
            await asyncio.wait_for(turn.task, timeout=5.0)
        await chat.gateway.close()
        return dispatched

    dispatched = asyncio.run(scenario())
    assert dispatched == []
    with engine.connect() as conn:
        kept_turn = deliveries.get_turn(conn, keep_tid)
    assert kept_turn is not None and kept_turn["state"] == "active"


@pytest.mark.asyncio
async def test_vibey_tail_probe_defers_running_job_without_full_transcript_load(engine, session, tmp_path: Path, monkeypatch):  # noqa: F811
    """Startup T2 defers a running job owned by an open Turn via bounded tail lookup
    (0 full load_for_run calls); once exited or non-deferred, it settles with 1 load_for_run (not 2)."""
    chat = _Chat(engine, tmp_path, _vibey_service(tmp_path, []))
    try:
        jobs = FakeJobHost()
        job_id = "job_running_1"
        jobs.states[job_id] = JobStatus("running")
        rendered_calls: list[str] = []

        async def render_recovered(call, jid, status, _watch_id):
            rendered_calls.append(f"{call.id}:{jid}:{status.state}")
            return None

        suite = ToolSuite(
            jobs=jobs,
            create_tools=lambda _jobs, _sink: [],
            render_recovered=render_recovered,
            find_job=lambda inst: job_id if inst.tool_call_id == "call_1" else None,
        )
        agent = VibeyAgent(chat.controller, engine=engine, state_dir=tmp_path / "agent_core", tool_suite=suite)
        with engine.begin() as conn:
            conn.execute(update(agent_sessions).where(agent_sessions.c.id == SESSION).values(workdir=str(tmp_path)))
            _claim_vibey_start(conn, chat.turns, SESSION, "trn_open_call", "msg_open_call", "run tool", workdir=str(tmp_path))
            turn = deliveries.get_turn(conn, "trn_open_call")
            assert turn is not None
            deliveries.bind_native_start(conn, "trn_open_call", expected_version=int(turn["version"]), runtime_key="vibey:dead", runtime_turn_id="rt1", native_turn_id="nat1")
            deliveries.materialize_start_acceptance(conn, turn_id="trn_open_call", evidence={"kind": "native_start"})
        agent.store.bind_agent(SESSION, "vibey", turn_id="trn_open_call")
        await agent.store.consume_input(SESSION, "msg_open_call", UserMessage((text("run tool"),)))
        call = ToolCallBlock(id="call_1", name="bash", arguments={"command": "sleep 60"})
        msg = AssistantMessage((call,), Origin("test", "anthropic", "m"), "tool_use")
        await agent.store.append_response(SESSION, msg, final=False)

        load_for_run_calls = 0
        orig_load_for_run = agent.store.load_for_run

        async def spy_load_for_run(sid: str):
            nonlocal load_for_run_calls
            load_for_run_calls += 1
            return await orig_load_for_run(sid)

        monkeypatch.setattr(agent.store, "load_for_run", spy_load_for_run)

        # 1. Startup recovery (defer_continued=True) with job still running: 0 load_for_run calls!
        unsettled = await agent.recover_runtime_state()
        assert unsettled == []
        assert load_for_run_calls == 0
        assert rendered_calls == []

        # 2. Once job exits, startup recovery settles it using 1 load_for_run (not 2!).
        jobs.states[job_id] = JobStatus("exited", exit_code=0)
        unsettled = await agent.recover_runtime_state()
        assert unsettled == []
        assert load_for_run_calls == 1
        assert rendered_calls == ["call_1:job_running_1:exited"]
    finally:
        await chat.gateway.close()


@pytest.mark.asyncio
async def test_vibey_tail_probe_falls_back_on_error_after_open_call_and_respects_reset(engine, session, tmp_path: Path):  # noqa: F811
    """Tail probe returns None (forcing full fallback) if a later error response has no tool calls,
    and returns () after a real conversation reset."""
    bot_sid = "ses_main"
    store = agent_transcript.SQLiteTranscriptStore(engine)
    chat = _Chat(engine, tmp_path, _vibey_service(tmp_path, []))
    try:
        with engine.begin() as conn:
            scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_reset", now=NOW)
            _insert_session(conn, bot_sid, scope_id)
            conn.execute(update(agent_sessions).where(agent_sessions.c.id == bot_sid).values(workdir=str(tmp_path)))
            _claim_vibey_start(conn, chat.turns, bot_sid, "trn_err", "msg_err", "go", workdir=str(tmp_path))
            turn = deliveries.get_turn(conn, "trn_err")
            assert turn is not None
            deliveries.bind_native_start(conn, "trn_err", expected_version=int(turn["version"]), runtime_key="vibey:dead", runtime_turn_id="rt_err", native_turn_id="nat_err")
            deliveries.materialize_start_acceptance(conn, turn_id="trn_err", evidence={"kind": "native_start"})
        await store.consume_input(bot_sid, "msg_err", UserMessage((text("go"),)))
        call = ToolCallBlock(id="call_earlier", name="read", arguments={"path": "/tmp/a"})
        await store.append_response(bot_sid, AssistantMessage((call,), Origin("test", "anthropic", "m"), "tool_use"), final=False)

        # Latest response has open tool call -> tail probe returns it directly.
        with engine.connect() as conn:
            tail = agent_transcript.load_tail_open_tool_calls(conn, bot_sid)
        assert tail is not None and len(tail) == 1 and tail[0][1].id == "call_earlier"

        # A trailing error response with no tool_calls makes the tail inconclusive -> None (fallback to full load_for_run).
        await store.append_response(bot_sid, AssistantMessage((), Origin("test", "anthropic", "m"), "error"), final=True)
        with engine.connect() as conn:
            assert agent_transcript.load_tail_open_tool_calls(conn, bot_sid) is None

        # Settle the earlier tool call, then perform a real conversation reset -> tail probe proves ().
        await store.append_tool_result(
            bot_sid,
            ToolResultMessage("call_earlier", "read", (text("done"),), is_error=False),
            details={},
        )
        reset_res = await store.reset_conversation(bot_sid, notice="reset")
        assert reset_res["ok"] is True
        with engine.connect() as conn:
            assert agent_transcript.load_tail_open_tool_calls(conn, bot_sid) == ()
    finally:
        await chat.gateway.close()
