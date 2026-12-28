"""Restart scenes for avibe-bot/avibe#6753, read at 61a3590e. Offline: no agent program, no model.

These assert what happens TODAY: a test PASSES where the fault exists and fails once it is repaired.

    uv run pytest -q tests/test_restart_scenes_b.py
    uv run pytest -q tests/test_restart_scenes_b.py -k case1
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from config.v2_sessions import ActivePollInfo
from core import restart_resume as restart_resume_mod
from core.handlers.command_handlers import CommandHandlers
from core.processing_indicator import ProcessingIndicatorService
from core.scheduled_tasks import ScheduledTaskService
from core.session_turns import DeliveryRequest, SessionTurnManager
from modules.agents.opencode import agent as opencode_agent_mod
from modules.agents.opencode import poll_loop as poll_loop_mod
from modules.agents.opencode.agent import OpenCodeAgent
from modules.agents.opencode.poll_loop import OpenCodePollLoop
from modules.agents.opencode.server import (
    PROTOCOL_V1,
    native_message_id_for_attempt,
    native_part_id_for_attempt,
)
from modules.agents.service import AgentService
from modules.im import MessageContext
from storage import message_deliveries as delivery_store
from storage.db import create_sqlite_engine
from storage.models import agent_runs, agent_sessions, metadata
from storage.sessions_service import SQLiteSessionsService
from tests.opencode_generation_fakes import FakeBinding

try:
    from storage.turn_resume_checkpoints import SQLiteTurnResumeCheckpointStore
except ImportError:  # origin/master
    SQLiteTurnResumeCheckpointStore = None  # type: ignore[assignment]


class _FakeOpenCodeServer:
    protocol = PROTOCOL_V1

    def __init__(
        self,
        generation_id: str,
        *,
        messages: list[dict[str, Any]] | None = None,
        status: dict[str, Any] | None = None,
        abort_ok: bool = True,
        abort_exc: Exception | None = None,
    ) -> None:
        self.generation_id = generation_id
        self.messages = list(messages or [])
        self.status = status
        self.abort_ok = abort_ok
        self.abort_exc = abort_exc
        self.active_run_sessions: set[str] = set()
        self.aborted: list[str] = []
        self.prompt_calls: list[dict[str, Any]] = []
        self.list_calls: int = 0

    async def mark_run_active(self, sid: str) -> None:
        self.active_run_sessions.add(sid)

    async def mark_run_inactive(self, sid: str) -> None:
        self.active_run_sessions.discard(sid)

    async def list_messages(self, _sid: str, _dir: str) -> list[dict[str, Any]]:
        self.list_calls += 1
        return list(self.messages)

    async def get_session_status(self, _sid: str, _dir: str) -> dict[str, Any] | None:
        return self.status

    async def abort_session(self, sid: str, _dir: str) -> bool:
        self.aborted.append(sid)
        if self.abort_exc is not None:
            raise self.abort_exc
        return self.abort_ok

    async def prompt_async(self, **kwargs: Any) -> None:
        self.prompt_calls.append(kwargs)

    def caller_context_binding_path(self) -> None:
        return None


class _SQLitePollFacade:
    """Thin wrapper over real SQLiteSessionsService matching OpenCodeAgent's sessions API."""

    def __init__(self, db_path: Path, engine) -> None:
        self._svc = SQLiteSessionsService(db_path=db_path)
        self._svc.engine = engine

    def add_active_poll(self, poll: ActivePollInfo) -> None:
        self._svc.upsert_active_poll(
            {
                "opencode_session_id": poll.opencode_session_id,
                "base_session_id": poll.base_session_id,
                "channel_id": poll.channel_id,
                "thread_id": poll.thread_id,
                "settings_key": poll.settings_key,
                "working_path": poll.working_path,
                "baseline_message_ids": list(poll.baseline_message_ids),
                "seen_tool_calls": list(poll.seen_tool_calls),
                "emitted_assistant_messages": list(poll.emitted_assistant_messages),
                "processing_indicator": dict(poll.processing_indicator or {}),
                "user_id": poll.user_id,
                "platform": poll.platform,
                "started_at": poll.started_at,
                "session_key": poll.session_key,
            }
        )

    def get_active_poll(self, session_id: str) -> ActivePollInfo | None:
        rows = self._svc.read_active_polls(session_id)
        raw = rows.get(session_id)
        if not raw:
            return None
        return ActivePollInfo(**raw)

    def get_all_active_polls(self) -> dict[str, ActivePollInfo]:
        return {
            sid: ActivePollInfo(**raw)
            for sid, raw in self._svc.read_active_polls().items()
        }

    def update_active_poll_state(self, sid: str, **kw: Any) -> None:
        current = self.get_active_poll(sid)
        if current is None:
            return
        for key, value in kw.items():
            setattr(current, key, value)
        self.add_active_poll(current)

    def remove_active_poll(self, sid: str, *, stopped: bool = False) -> None:
        self._svc.delete_active_poll(sid, stopped=stopped)

    def get_agent_session_runtime_marker(self, *_a: Any, **_k: Any) -> Any:
        return None

    def set_agent_session_runtime_marker(self, *_a: Any, **_k: Any) -> None:
        return None


def _make_context(session_id: str, *, platform: str = "avibe", channel_id: str | None = None) -> MessageContext:
    return MessageContext(
        user_id="user-1",
        channel_id=channel_id or session_id,
        platform=platform,
        thread_id="t1",
        platform_specific={
            "workbench_session_id": session_id if platform == "avibe" else None,
            "agent_session_id": session_id,
            "platform": platform,
            "agent_session_target": {
                "id": session_id,
                "agent_name": "opencode",
                "agent_backend": "opencode",
                "session_anchor": session_id,
            },
        },
    )


def _seed_session(engine, session_id: str, *, backend: str = "opencode", native_session_id: str = "") -> None:
    now = "2026-12-28T00:00:00+00:00"
    with engine.begin() as conn:
        conn.execute(
            agent_sessions.insert().values(
                id=session_id,
                scope_id=None,
                agent_id=None,
                agent_name=backend,
                agent_backend=backend,
                agent_variant=backend,
                model="openai/gpt-5",
                reasoning_effort=None,
                session_anchor=session_id,
                workdir="/tmp/work",
                native_session_id=native_session_id,
                title=None,
                status="active",
                visibility="foreground",
                pinned=0,
                agent_status="running",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )


def _build_real_stack(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    session_id: str,
    server: _FakeOpenCodeServer,
    platform: str = "avibe",
    can_reattach: bool = True,
    backend: str = "opencode",
):
    db_path = tmp_path / "state.sqlite"
    engine = create_sqlite_engine(db_path)
    metadata.create_all(engine)
    _seed_session(engine, session_id, backend=backend)
    sessions = _SQLitePollFacade(db_path, engine)

    statuses: list[tuple[str, str]] = []
    notices: list[dict[str, Any]] = []
    results: list[tuple[str, dict[str, Any]]] = []
    outputs: list[Any] = []
    starts: list[tuple[str, str]] = []

    class _Controller:
        def __init__(self) -> None:
            self.config = SimpleNamespace(language="en", platform=platform)
            self._delivery_recovery_complete = asyncio.Event()
            self.im_client = SimpleNamespace(is_transport_ready=lambda _p: True)
            self.settings_manager = SimpleNamespace()
            self.sessions = sessions
            self.session_manager = SimpleNamespace()
            self.agent_service = AgentService(self)
            self.session_handler = SimpleNamespace(
                get_base_session_id=lambda ctx, source="human": str(
                    ((ctx.platform_specific or {}).get("agent_session_target") or {}).get("session_anchor")
                    or (ctx.platform_specific or {}).get("agent_session_id")
                    or session_id
                ),
                get_working_path=lambda _ctx: "/tmp/work",
            )
            self.command_handler = CommandHandlers(self)
            self.processing_indicator = ProcessingIndicatorService(self)
            self.session_turns = SessionTurnManager(
                self,
                build_context=lambda sid: _make_context(sid, platform=platform),
            )
            self.session_turns._engine = engine

        @staticmethod
        def _session_id_from_context(context: MessageContext) -> str | None:
            spec = context.platform_specific or {}
            return str(spec.get("agent_session_id") or spec.get("workbench_session_id") or "") or None

        @staticmethod
        def resolve_agent_for_context(_context: MessageContext) -> str:
            return backend

        @staticmethod
        def _get_session_key(context: MessageContext) -> str:
            return f"{platform}::{session_id}"

        def set_agent_status(self, sid: str, status: str) -> None:
            statuses.append((sid, status))

        async def emit_agent_message(self, context: MessageContext, message_type: str, text: str, **kwargs: Any):
            notices.append(
                {
                    "type": message_type,
                    "text": text,
                    "turn_id": (context.platform_specific or {}).get("turn_token"),
                    "kwargs": kwargs,
                }
            )
            return f"msg-{len(notices)}"

        def get_im_client_for_context(self, _ctx: MessageContext):
            return self.im_client

        def is_im_transport_ready(self, _p: str) -> bool:
            return True

    controller = _Controller()

    async def fake_run(_sid, _ctx, text, **kwargs):
        starts.append((str(kwargs.get("logical_turn_id") or ""), text))

    controller.session_turns._run = fake_run

    agent = OpenCodeAgent.__new__(OpenCodeAgent)
    agent.name = "opencode"
    agent.controller = controller
    agent.sessions = sessions
    agent._poll_loop = OpenCodePollLoop(agent)
    lock = asyncio.Lock()
    req_sessions: dict[str, tuple[Any, ...]] = {}
    agent._session_manager = SimpleNamespace(
        get_session_lock=lambda _b: lock,
        set_request_session=lambda b, *rest: req_sessions.__setitem__(b, rest),
        pop_request_session=lambda b: req_sessions.pop(b, None),
        get_request_session=lambda b: req_sessions.get(b),
        get_agent_session_id=lambda _b: session_id,
        set_agent_session_id=lambda *_a, **_k: None,
        list_all=lambda: dict(req_sessions),
    )
    agent._active_requests = {}
    agent._user_stopped_sessions = set()
    agent._stopped_request_tasks = set()
    agent._steering_states = {}
    agent._restored_poll_servers = {}
    agent._settling_request_tasks = set()
    agent._restart_owner_interrupts = {}
    agent._restore_lock = asyncio.Lock()
    agent._polls_awaiting_restore = set()
    agent._pending_poll_deletes = {}
    agent._session_generations = {}
    agent._runtime = SimpleNamespace(current=lambda: None)
    agent._schedule_reap = lambda: None

    async def _emit_result(context: MessageContext, text: str, **kwargs: Any):
        results.append((text, kwargs))
        turn_id = str((context.platform_specific or {}).get("turn_token") or "")
        if turn_id:
            await controller.session_turns.terminalize_turn(turn_id, outcome="completed")

    agent.emit_result_message = AsyncMock(side_effect=_emit_result)
    agent._remove_ack_reaction = AsyncMock()

    async def _acquire_binding(_poll_info):
        return FakeBinding(server), can_reattach

    agent._acquire_restored_poll_binding = _acquire_binding
    agent._bind_restored_poll = AsyncMock(return_value=FakeBinding(server))
    agent._release_binding = AsyncMock()
    controller.agent_service.agents["opencode"] = agent

    monkeypatch.setattr(opencode_agent_mod, "bind_caller_context_session", lambda *_a, **_k: True)
    monkeypatch.setattr(opencode_agent_mod, "unbind_caller_context_session", lambda *_a, **_k: True)
    monkeypatch.setattr(opencode_agent_mod, "other_runtimes_live_records", lambda: [])
    monkeypatch.setattr(opencode_agent_mod, "verify_session_not_downgraded", lambda *_a, **_k: None)
    monkeypatch.setattr(poll_loop_mod, "_speaks", lambda _tid: False)
    monkeypatch.setattr(poll_loop_mod, "_POLL_INTERVAL_SECONDS", 0.01)

    real_emit_output = poll_loop_mod.emit_output

    async def _capture_emit_output(ctrl, ctx, event):
        outputs.append(event)
        return await real_emit_output(ctrl, ctx, event)

    monkeypatch.setattr(opencode_agent_mod, "emit_output", _capture_emit_output)
    monkeypatch.setattr(poll_loop_mod, "emit_output", _capture_emit_output)

    return SimpleNamespace(
        db_path=db_path,
        engine=engine,
        sessions=sessions,
        controller=controller,
        turns=controller.session_turns,
        agent=agent,
        server=server,
        statuses=statuses,
        notices=notices,
        results=results,
        outputs=outputs,
        starts=starts,
    )


def _seed_opencode_turn(
    engine,
    turns: SessionTurnManager,
    *,
    session_id: str,
    turn_id: str,
    delivery_id: str,
    native_turn_id: str | None = None,
    bind_active: bool = True,
    platform: str = "avibe",
    content: str = "do work",
    run_id: str | None = None,
) -> str:
    now = "2026-12-28T00:00:01+00:00"
    with engine.begin() as conn:
        if run_id is not None:
            conn.execute(
                agent_runs.insert().values(
                    id=run_id,
                    run_type="agent_run",
                    session_id=session_id,
                    delivery_id=delivery_id,
                    status="running",
                    cancel_requested=0,
                    metadata_json="{}",
                    created_at=now,
                    updated_at=now,
                )
            )
        extra_meta = {"agent_run_id": run_id} if run_id is not None else {}
        delivery = delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id=session_id,
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id=session_id,
                platform=platform,
                author="user",
                source="harness" if run_id else "human",
                text=content,
                content=None,
                metadata=extra_meta or None,
            ),
            dispatch_text=content,
        )
        owner = SimpleNamespace(
            session_id=session_id,
            backend="opencode",
            session_anchor=session_id,
            workdir="/tmp/work",
            admitted=True,
            identity=None,
        )
        assert (
            turns._claim_start_batch(
                conn,
                owner=owner,
                turn_id=turn_id,
                session_id=session_id,
                backend="opencode",
                deliveries=[delivery],
                dispatch_text=content,
            )
            is not None
        )
        turn = delivery_store.get_turn(conn, turn_id)
        assert turn is not None
        if bind_active:
            bound = delivery_store.bind_native_start(
                conn,
                turn_id,
                expected_version=int(turn["version"]),
                runtime_key=session_id,
                runtime_turn_id=native_turn_id or f"opencode:oc:1",
                native_turn_id=native_turn_id or f"opencode:oc:1",
            )
            assert bound is not None
            delivery_store.materialize_start_acceptance(
                conn,
                turn_id=turn_id,
                evidence={"kind": "native_start"},
            )
            return str(bound["start_attempt_id"])
        return str(turn["start_attempt_id"])


def _make_active_poll(
    *,
    oc_sid: str,
    session_id: str,
    generation_id: str,
    attempt_id: str | None,
    turn_id: str,
    platform: str = "avibe",
) -> ActivePollInfo:
    indicator: dict[str, Any] = {
        "platform": platform,
        "channel_id": session_id,
        "user_id": "user-1",
        "opencode_generation_id": generation_id,
        "opencode_protocol": PROTOCOL_V1,
        "opencode_native_steering": {
            "target_session_id": session_id,
            "logical_turn_id": turn_id,
        },
    }
    if attempt_id is not None:
        indicator["delivery_start_attempt_id"] = attempt_id
    return ActivePollInfo(
        opencode_session_id=oc_sid,
        base_session_id=session_id,
        channel_id=session_id,
        thread_id="t1",
        settings_key=f"{platform}::{session_id}",
        working_path="/tmp/work",
        platform=platform,
        baseline_message_ids=[],
        processing_indicator=indicator,
    )


def _user_attempt_msg(attempt_id: str, text: str = "do work") -> dict[str, Any]:
    return {
        "info": {
            "id": native_message_id_for_attempt(attempt_id),
            "role": "user",
            "time": {"created": 2000},
        },
        "parts": [
            {
                "id": native_part_id_for_attempt(attempt_id),
                "type": "text",
                "text": text,
            }
        ],
    }


# ---------------------------------------------------------------------------
# CASE 1: Refused reattach enters manual hold (abort refused/timed out),
# then _delivery_recovery_complete releases the refused poll loop anyway:
# it overwrites checkpoint.native_session_id and delivers the wrong session's answer!
# ---------------------------------------------------------------------------
def test_case1_refused_reattach_manual_hold_poll_still_runs_and_delivers_wrong_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        session_id = "ses_c1"
        turn_id = "turn_c1"
        server = _FakeOpenCodeServer(
            "ocg_live",
            messages=[
                {
                    "info": {"id": "msg_wrong_stream", "role": "assistant", "time": {"created": 2001}},
                    "parts": [{"id": "prt_stream", "type": "text", "text": "wrong..."}],
                }
            ],
            status={"type": "busy"},
            abort_ok=False,
        )
        h = _build_real_stack(tmp_path, monkeypatch, session_id=session_id, server=server)
        try:
            attempt_id = _seed_opencode_turn(
                h.engine,
                h.turns,
                session_id=session_id,
                turn_id=turn_id,
                delivery_id="del_c1",
                native_turn_id="opencode:oc_wrong:1",
            )
            SQLiteTurnResumeCheckpointStore(h.engine).upsert(
                {
                    "turn_id": turn_id,
                    "session_id": session_id,
                    "backend": "opencode",
                    "native_session_id": "oc_original",
                    "native_turn_id": "opencode:oc_original:ocg_old",
                    "effects": [
                        {
                            "effect_id": "eff-orig",
                            "tool": "write",
                            "state": "started",
                            "risk": "local_change",
                            "input_summary": "orig.txt",
                        }
                    ],
                }
            )
            poll = _make_active_poll(
                oc_sid="oc_wrong",
                session_id=session_id,
                generation_id="ocg_live",
                attempt_id=attempt_id,
                turn_id=turn_id,
            )
            h.sessions.add_active_poll(poll)
            h.turns.RESTART_OWNER_RETIRE_RETRY_DELAYS = ()

            assert await h.agent.restore_active_polls({"avibe"}) == 1
            assert await h.turns.recover_durable_delivery_state(session_id, service_restart=True) == [session_id]

            cp_before = SQLiteTurnResumeCheckpointStore(h.engine).get(turn_id)
            assert cp_before is not None and cp_before["manual_required"] is True
            assert cp_before["native_session_id"] == "oc_original"

            # Now startup finishes -> Controller._recover_runtime_owners sets _delivery_recovery_complete.
            h.controller._delivery_recovery_complete.set()

            # Wait until refused poll overwrites checkpoint.native_session_id with oc_wrong.
            for _ in range(50):
                cp_mid = SQLiteTurnResumeCheckpointStore(h.engine).get(turn_id)
                if cp_mid and cp_mid.get("native_session_id") == "oc_wrong":
                    break
                await asyncio.sleep(0.01)

            assert cp_mid is not None and cp_mid["native_session_id"] == "oc_wrong"

            # Now oc_wrong finishes; the refused poll delivers oc_wrong's answer & completes turn_c1!
            server.messages = [
                _user_attempt_msg(attempt_id),
                {
                    "info": {
                        "id": "msg_wrong_final",
                        "role": "assistant",
                        "finish": "stop",
                        "time": {"created": 2001, "completed": 2002},
                    },
                    "parts": [{"id": "prt_wrong_text", "type": "text", "text": "WRONG SESSION ANSWER"}],
                },
            ]
            server.status = {"type": "idle"}
            await asyncio.wait_for(
                asyncio.gather(*list(h.agent._active_requests.values())),
                timeout=3.0,
            )

            with h.engine.connect() as conn:
                turn_after = delivery_store.get_turn(conn, turn_id)
            print("CASE1_CP_BEFORE:", cp_before["native_session_id"], "CP_OVERWRITTEN:", cp_mid["native_session_id"])
            print("CASE1_RESULTS:", [t for t, _ in h.results])
            print("CASE1_TURN_AFTER:", turn_after["state"], turn_after["terminal_outcome"])
            assert [t for t, _ in h.results] == ["WRONG SESSION ANSWER"]
            assert turn_after["state"] == "terminal"
            assert turn_after["terminal_outcome"] == "completed"
        finally:
            h.engine.dispose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# CASE 2A + 2B: Refused reattach accepts native abort, slow cleanup exhausts
# budget -> manual hold -> cleanup finishes removing active_poll -> Turn stays
# active FOREVER blocking the queue even across restarts (BOTH with and without
# an already-pending Stop before restart!).
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("had_pending_stop", [False, True])
def test_case2_slow_cleanup_after_accepted_abort_strands_turn_active_forever_even_with_pending_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    had_pending_stop: bool,
) -> None:
    async def _run() -> None:
        session_id = f"ses_c2_{int(had_pending_stop)}"
        turn_id = f"turn_c2_{int(had_pending_stop)}"
        server = _FakeOpenCodeServer(
            "ocg_live",
            messages=[
                {"info": {"id": "msg_run", "role": "assistant", "time": {"created": 2001}}, "parts": []}
            ],
            status={"type": "busy"},
            abort_ok=True,
        )
        h = _build_real_stack(tmp_path, monkeypatch, session_id=session_id, server=server)
        try:
            attempt_id = _seed_opencode_turn(
                h.engine,
                h.turns,
                session_id=session_id,
                turn_id=turn_id,
                delivery_id=f"del_c2_{int(had_pending_stop)}",
                native_turn_id="opencode:oc_wrong:1",
            )
            if had_pending_stop:
                with h.engine.begin() as conn:
                    t = delivery_store.get_turn(conn, turn_id)
                    delivery_store.cas_turn(
                        conn,
                        turn_id,
                        expected_version=int(t["version"]),
                        expected_states=("active",),
                        values={
                            "control_mode": "stop_only",
                            "control_state": "pending",
                            "control_attempt_id": delivery_store.new_attempt_id(),
                            "control_expected_native_turn_id": "opencode:oc_wrong:1",
                        },
                    )
            SQLiteTurnResumeCheckpointStore(h.engine).upsert(
                {
                    "turn_id": turn_id,
                    "session_id": session_id,
                    "backend": "opencode",
                    "native_session_id": "oc_original",
                    "native_turn_id": "opencode:oc_original:ocg_old",
                    "effects": [],
                }
            )
            queued = await h.turns.deliver(
                DeliveryRequest(session_id=session_id, priority="p3", content="waiting behind"),
                context=_make_context(session_id),
            )
            assert queued.state == "queued"

            poll = _make_active_poll(
                oc_sid="oc_wrong",
                session_id=session_id,
                generation_id="ocg_live",
                attempt_id=attempt_id,
                turn_id=turn_id,
            )
            h.sessions.add_active_poll(poll)

            cleanup_started = asyncio.Event()
            release_cleanup = asyncio.Event()
            orig_retire = h.agent._retire_active_poll

            async def slow_retire(*args, **kwargs):
                cleanup_started.set()
                await release_cleanup.wait()
                return await orig_retire(*args, **kwargs)

            h.agent._retire_active_poll = slow_retire
            monkeypatch.setattr(opencode_agent_mod, "_RESTART_OWNER_CLEANUP_TIMEOUT_SECONDS", 0.02)
            h.turns.RESTART_OWNER_RETIRE_RETRY_DELAYS = (0.01,)

            assert await h.agent.restore_active_polls({"avibe"}) == 1
            restored_task = h.agent._active_requests[session_id]

            await h.turns.recover_durable_delivery_state(session_id, service_restart=True)
            await asyncio.wait_for(cleanup_started.wait(), timeout=1.0)

            release_cleanup.set()
            await asyncio.wait_for(asyncio.gather(restored_task, return_exceptions=True), timeout=2.0)

            assert h.sessions.get_active_poll("oc_wrong") is None
            assert h.agent._active_requests == {}

            # Next restart cannot clear it either because active_poll is gone and opencode is not in _NON_RESTORABLE_RUNTIME_BACKENDS
            monkeypatch.setattr(restart_resume_mod, "PROCESS_TOKEN", f"next-proc-{had_pending_stop}")
            assert await h.agent.restore_active_polls({"avibe"}) == 0
            recovered2 = await h.turns.recover_durable_delivery_state(session_id, service_restart=True)

            with h.engine.connect() as conn:
                turn_row = delivery_store.get_turn(conn, turn_id)
                queued_row = delivery_store.get_delivery(conn, str(queued.delivery_id))
            print(
                f"CASE2(pending_stop={had_pending_stop}): turn_state={turn_row['state']} "
                f"control_state={turn_row['control_state']} queued={queued_row['state']} "
                f"recovered_next_restart={recovered2} aborts={server.aborted}"
            )
            assert turn_row["state"] == "active"
            assert queued_row["state"] == "queued"
            assert recovered2 == []
            if had_pending_stop:
                assert turn_row["control_state"] == "reconciling"
        finally:
            h.engine.dispose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# CASE 2C: User presses Stop WHILE slow cleanup is running after
# retire_restored_owner set state.closing=True -> _cancel_durable_owner sees
# restored_identity=None, releases Turn 1 and starts queued Turn 2, then Turn 1's
# finally calls _retire_active_poll without checking poll owner and DELETES Turn 2's
# brand-new active_poll!
# ---------------------------------------------------------------------------
def test_case2c_stop_during_slow_retirement_cleanup_starts_successor_whose_poll_old_task_deletes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        session_id = "ses_c2c"
        turn_id = "turn_c2c"
        server = _FakeOpenCodeServer(
            "ocg_live",
            messages=[{"info": {"id": "msg_run", "role": "assistant", "time": {"created": 2001}}, "parts": []}],
            status={"type": "busy"},
            abort_ok=True,
        )
        h = _build_real_stack(tmp_path, monkeypatch, session_id=session_id, server=server)
        try:
            attempt_id = _seed_opencode_turn(
                h.engine,
                h.turns,
                session_id=session_id,
                turn_id=turn_id,
                delivery_id="del_c2c",
                native_turn_id="opencode:oc_shared:1",
            )
            SQLiteTurnResumeCheckpointStore(h.engine).upsert(
                {
                    "turn_id": turn_id,
                    "session_id": session_id,
                    "backend": "opencode",
                    "native_session_id": "oc_original",
                    "effects": [],
                }
            )
            queued = await h.turns.deliver(
                DeliveryRequest(session_id=session_id, priority="p3", content="turn 2 work"),
                context=_make_context(session_id),
            )
            assert queued.state == "queued"

            poll1 = _make_active_poll(
                oc_sid="oc_shared",
                session_id=session_id,
                generation_id="ocg_live",
                attempt_id=attempt_id,
                turn_id=turn_id,
            )
            h.sessions.add_active_poll(poll1)

            cleanup_started = asyncio.Event()
            release_cleanup = asyncio.Event()
            orig_retire = h.agent._retire_active_poll

            async def slow_retire(*args, **kwargs):
                cleanup_started.set()
                await release_cleanup.wait()
                return await orig_retire(*args, **kwargs)

            h.agent._retire_active_poll = slow_retire
            monkeypatch.setattr(opencode_agent_mod, "_RESTART_OWNER_CLEANUP_TIMEOUT_SECONDS", 0.02)
            h.turns.RESTART_OWNER_RETIRE_RETRY_DELAYS = (0.01,)

            # When Turn 2 starts via _run, it persists its own new active_poll on oc_shared!
            async def start_turn2(_sid, _ctx, text, **kwargs):
                t2_id = str(kwargs.get("logical_turn_id") or "")
                h.starts.append((t2_id, text))
                h.sessions.add_active_poll(
                    _make_active_poll(
                        oc_sid="oc_shared",
                        session_id=session_id,
                        generation_id="ocg_live",
                        attempt_id="atm_" + "99" * 16,
                        turn_id=t2_id,
                    )
                )
                await server.mark_run_active("oc_shared")

            h.turns._run = start_turn2

            assert await h.agent.restore_active_polls({"avibe"}) == 1
            restored_task = h.agent._active_requests[session_id]

            await h.turns.recover_durable_delivery_state(session_id, service_restart=True)
            await asyncio.wait_for(cleanup_started.wait(), timeout=1.0)

            # Turn 1's cleanup is STILL IN FLIGHT, and user presses Stop!
            stop_res = await h.turns.cancel(session_id, person_stop=True, wait_for_interrupt=True)
            assert stop_res["ok"] is True
            assert len(h.starts) == 1
            turn2_id = h.starts[0][0]
            poll_before_old_cleanup_ends = h.sessions.get_active_poll("oc_shared")
            assert poll_before_old_cleanup_ends is not None
            assert poll_before_old_cleanup_ends.processing_indicator["opencode_native_steering"]["logical_turn_id"] == turn2_id

            # Now Turn 1's delayed finally finishes -> it deletes Turn 2's active_poll & clears run marker!
            release_cleanup.set()
            await asyncio.wait_for(asyncio.gather(restored_task, return_exceptions=True), timeout=2.0)

            poll_after = h.sessions.get_active_poll("oc_shared")
            print(
                f"CASE2C: turn2_id={turn2_id} poll_after_old_cleanup={poll_after} "
                f"active_run_sessions={server.active_run_sessions}"
            )
            assert poll_after is None
            assert "oc_shared" not in server.active_run_sessions
        finally:
            h.engine.dispose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# CASE 4: Stopping a restored OpenCode Turn that owns a real Agent Run marks
# the Turn completed/terminal_result (forgetting settled_by='stopped'),
# leaving the Agent Run stuck 'running' FOREVER even across restarts!
# ---------------------------------------------------------------------------
def test_case4_stop_restored_opencode_turn_marks_completed_and_strands_agent_run_forever(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        session_id = "ses_c4_run"
        turn_id = "turn_c4_run"
        run_id = "run_c4_stuck"
        server = _FakeOpenCodeServer(
            "ocg_live",
            messages=[{"info": {"id": "msg_busy", "role": "assistant", "time": {"created": 2001}}, "parts": []}],
            status={"type": "busy"},
            abort_ok=True,
        )
        h = _build_real_stack(tmp_path, monkeypatch, session_id=session_id, server=server)
        try:
            # Wire real SQLite-backed ScheduledTaskService settlement path
            from storage.background import SQLiteBackgroundTaskStore

            sched_store = SQLiteBackgroundTaskStore(db_path=h.db_path)
            sched_store.engine = h.engine
            sched_svc = ScheduledTaskService.__new__(ScheduledTaskService)
            sched_svc.controller = h.controller
            sched_svc.request_store = SimpleNamespace(sqlite_backend=sched_store)
            sched_svc._t = lambda k, **_kw: k
            sched_svc._project_terminal_definition_result = lambda *_a, **_k: None
            sched_svc._wake_runtime_work = lambda *_a, **_k: None
            h.controller.scheduled_task_service = sched_svc

            attempt_id = _seed_opencode_turn(
                h.engine,
                h.turns,
                session_id=session_id,
                turn_id=turn_id,
                delivery_id="del_c4_run",
                native_turn_id="opencode:oc_live:1",
                run_id=run_id,
            )
            poll = _make_active_poll(
                oc_sid="oc_live",
                session_id=session_id,
                generation_id="ocg_live",
                attempt_id=attempt_id,
                turn_id=turn_id,
            )
            h.sessions.add_active_poll(poll)

            async def _dispatch_emit(context, message_type, text, **kwargs):
                output = kwargs.get("output")
                is_error = bool(kwargs.get("is_error"))
                if message_type == "result" and output is not None and output.completes_turn:
                    h.turns.on_terminal_result(
                        context,
                        is_error=is_error,
                        settled_by=output.settled_by,
                        terminal_evidence={
                            "result_text": text,
                            "settles_run": output.settles_run,
                        },
                    )
                    h.turns.on_terminal_delivery_complete(context)
                return "msg-stop"

            h.controller.emit_agent_message = _dispatch_emit

            assert await h.agent.restore_active_polls({"avibe"}) == 1
            assert await h.turns.recover_durable_delivery_state(session_id, service_restart=True) == [session_id]
            h.controller._delivery_recovery_complete.set()
            await asyncio.sleep(0.02)

            # Person presses Stop on the restored OpenCode Turn!
            cancel_res = await h.turns.cancel(session_id, person_stop=True, wait_for_interrupt=True)

            # Even a subsequent restart recovery pass runs settle_agent_runs_from_terminal_turn again:
            await h.turns.recover_durable_delivery_state(session_id, service_restart=True)

            with h.engine.connect() as conn:
                terminal = delivery_store.get_turn(conn, turn_id)
                run_row = conn.execute(select(agent_runs).where(agent_runs.c.id == run_id)).mappings().one()
            print(
                f"CASE4: cancel={cancel_res} turn={terminal['state']}/{terminal['terminal_outcome']}/{terminal['settled_by']} "
                f"run_status={run_row['status']}"
            )
            assert cancel_res["ok"] is True
            assert terminal["state"] == "terminal"
            assert terminal["terminal_outcome"] == "completed"
            assert terminal["settled_by"] == "terminal_result"
            assert run_row["status"] == "running"
        finally:
            h.engine.dispose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# CASE 5A: IM OpenCode (Slack/Discord/Telegram/Lark/WeChat) OR deferred Web
# OpenCode with pending Stop before restart -> _on_im_ready restores poll after
# startup recovery already ran -> pending Stop is NEVER executed, work finishes!
# ---------------------------------------------------------------------------
def test_case5a_im_opencode_pending_stop_ignored_after_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        session_id = "ses_slack_5a"
        turn_id = "turn_slack_5a"
        server = _FakeOpenCodeServer(
            "ocg_slack",
            messages=[
                {"info": {"id": "msg_stream", "role": "assistant", "time": {"created": 2001}}, "parts": []}
            ],
            status={"type": "busy"},
            abort_ok=True,
        )
        h = _build_real_stack(tmp_path, monkeypatch, session_id=session_id, server=server, platform="slack")
        try:
            attempt_id = _seed_opencode_turn(
                h.engine,
                h.turns,
                session_id=session_id,
                turn_id=turn_id,
                delivery_id="del_slack_5a",
                native_turn_id="opencode:oc_slack:old_task",
                platform="slack",
            )
            # Pending Stop recorded before restart!
            with h.engine.begin() as conn:
                t = delivery_store.get_turn(conn, turn_id)
                delivery_store.cas_turn(
                    conn,
                    turn_id,
                    expected_version=int(t["version"]),
                    expected_states=("active",),
                    values={
                        "control_mode": "stop_only",
                        "control_state": "pending",
                        "control_attempt_id": delivery_store.new_attempt_id(),
                        "control_expected_native_turn_id": "opencode:oc_slack:old_task",
                    },
                )
            poll = _make_active_poll(
                oc_sid="oc_slack",
                session_id=session_id,
                generation_id="ocg_slack",
                attempt_id=attempt_id,
                turn_id=turn_id,
                platform="slack",
            )
            h.sessions.add_active_poll(poll)

            # Startup sequence exactly as Controller._on_runtime_ready does:
            assert await h.agent.restore_active_polls({"avibe"}) == 0
            recovered = await h.turns.recover_durable_delivery_state(service_restart=True)
            h.controller._delivery_recovery_complete.set()

            # Later, Slack connects (_on_im_ready calls restore_active_polls({"slack"})):
            assert await h.agent.restore_active_polls({"slack"}) == 1
            await asyncio.sleep(0.03)

            # OpenCode finishes its answer even though Stop was pending before restart!
            server.messages = [
                _user_attempt_msg(attempt_id),
                {
                    "info": {
                        "id": "msg_slack_done",
                        "role": "assistant",
                        "finish": "stop",
                        "time": {"created": 2001, "completed": 2002},
                    },
                    "parts": [{"id": "prt_s", "type": "text", "text": "UNSTOPPED SLACK ANSWER"}],
                },
            ]
            server.status = {"type": "idle"}
            await asyncio.wait_for(
                asyncio.gather(*list(h.agent._active_requests.values())),
                timeout=3.0,
            )

            with h.engine.connect() as conn:
                turn_after = delivery_store.get_turn(conn, turn_id)
            print(
                f"CASE5A: recovered_at_boot={recovered} aborts={server.aborted} "
                f"results={[t for t, _ in h.results]} turn={turn_after['state']}/{turn_after['terminal_outcome']}/ctrl={turn_after['control_state']}"
            )
            assert server.aborted == []
            assert [t for t, _ in h.results] == ["UNSTOPPED SLACK ANSWER"]
            assert turn_after["terminal_outcome"] == "completed"
        finally:
            h.engine.dispose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# CASE 5B: IM (or deferred Web) OpenCode killed right after prompt_async
# before bind_native_start -> startup recovery marks start_receipt_outcome='unknown'
# leaving state='starting' -> _on_im_ready / _restore_left_polls restores poll ->
# person presses Stop (1st, 2nd, 3rd time) -> cancel() returns ok=True WITHOUT
# EVER CALLING abort_session! Work CANNOT be stopped!
# ---------------------------------------------------------------------------
def test_case5b_late_restored_starting_opencode_turn_cannot_be_stopped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        session_id = "ses_slack_5b"
        turn_id = "turn_slack_5b"
        server = _FakeOpenCodeServer(
            "ocg_slack",
            messages=[
                {"info": {"id": "msg_cmd", "role": "assistant", "time": {"created": 2001}}, "parts": []}
            ],
            status={"type": "busy"},
            abort_ok=True,
        )
        h = _build_real_stack(tmp_path, monkeypatch, session_id=session_id, server=server, platform="slack")
        try:
            # Turn was killed after prompt_async, before bind_native_start (state='starting', native_turn_id=None).
            attempt_id = _seed_opencode_turn(
                h.engine,
                h.turns,
                session_id=session_id,
                turn_id=turn_id,
                delivery_id="del_slack_5b",
                bind_active=False,
                platform="slack",
            )
            server.messages = [_user_attempt_msg(attempt_id), *server.messages]
            poll = _make_active_poll(
                oc_sid="oc_slack_5b",
                session_id=session_id,
                generation_id="ocg_slack",
                attempt_id=attempt_id,
                turn_id=turn_id,
                platform="slack",
            )
            h.sessions.add_active_poll(poll)

            # Startup: _on_runtime_ready runs before Slack connects -> marks start_receipt_outcome='unknown', state stays 'starting'.
            assert await h.agent.restore_active_polls({"avibe"}) == 0
            await h.turns.recover_durable_delivery_state(service_restart=True)
            h.controller._delivery_recovery_complete.set()

            # Slack connects and restores the live poll (OpenCode IS running the command).
            assert await h.agent.restore_active_polls({"slack"}) == 1
            await asyncio.sleep(0.02)

            # User presses Stop TWICE!
            stop1 = await h.turns.cancel(session_id, person_stop=True, wait_for_interrupt=True)
            stop2 = await h.turns.cancel(session_id, person_stop=True, wait_for_interrupt=True)

            with h.engine.connect() as conn:
                turn_mid = delivery_store.get_turn(conn, turn_id)
            print(
                f"CASE5B: stop1={stop1} stop2={stop2} aborts={server.aborted} "
                f"turn_state={turn_mid['state']} control_state={turn_mid['control_state']} "
                f"poll_still_running={not h.agent._active_requests[session_id].done()}"
            )
            assert stop1["ok"] is True
            assert stop2["ok"] is True
            assert server.aborted == []
            assert not h.agent._active_requests[session_id].done()
            assert turn_mid["state"] == "starting"
            assert turn_mid["control_state"] == "pending"

            # Cleanup background poll task
            for t in list(h.agent._active_requests.values()):
                t.cancel()
                await asyncio.gather(t, return_exceptions=True)
        finally:
            h.engine.dispose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# CASE 6: On a restored OpenCode Turn, if the 1st Stop hits a transient error
# (control_state='reconciling'), pressing Stop again NEVER retries abort_session
# (because _unknown_interrupts is only populated for Claude)!
# ---------------------------------------------------------------------------
def test_case6_opencode_stop_after_transient_stop_error_never_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        session_id = "ses_c6"
        turn_id = "turn_c6"
        server = _FakeOpenCodeServer(
            "ocg_live",
            messages=[{"info": {"id": "msg_busy", "role": "assistant", "time": {"created": 2001}}, "parts": []}],
            status={"type": "busy"},
            abort_ok=True,
        )
        h = _build_real_stack(tmp_path, monkeypatch, session_id=session_id, server=server)
        try:
            attempt_id = _seed_opencode_turn(
                h.engine,
                h.turns,
                session_id=session_id,
                turn_id=turn_id,
                delivery_id="del_c6",
                native_turn_id="opencode:oc_live:1",
            )
            poll = _make_active_poll(
                oc_sid="oc_live",
                session_id=session_id,
                generation_id="ocg_live",
                attempt_id=attempt_id,
                turn_id=turn_id,
            )
            h.sessions.add_active_poll(poll)

            assert await h.agent.restore_active_polls({"avibe"}) == 1
            assert await h.turns.recover_durable_delivery_state(session_id, service_restart=True) == [session_id]
            h.controller._delivery_recovery_complete.set()
            await asyncio.sleep(0.02)

            # 1st Stop fails with a transient exception inside command_handler.handle_stop (e.g. context/transport blip)
            orig_stop = h.controller.command_handler.handle_stop
            calls = 0

            async def flaky_stop(ctx):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise RuntimeError("transient ipc error")
                return await orig_stop(ctx)

            h.controller.command_handler.handle_stop = flaky_stop

            stop1 = await h.turns.cancel(session_id, person_stop=True, wait_for_interrupt=True)
            # Now OpenCode is healthy again, user presses Stop a 2nd time!
            stop2 = await h.turns.cancel(session_id, person_stop=True, wait_for_interrupt=True)

            with h.engine.connect() as conn:
                turn_after = delivery_store.get_turn(conn, turn_id)
            print(
                f"CASE6: stop1={stop1} stop2={stop2} handle_stop_calls={calls} "
                f"aborts={server.aborted} control_state={turn_after['control_state']}"
            )
            assert calls == 1
            assert server.aborted == []
            assert turn_after["control_state"] == "reconciling"
            assert not h.agent._active_requests[session_id].done()

            for t in list(h.agent._active_requests.values()):
                t.cancel()
                await asyncio.gather(t, return_exceptions=True)
        finally:
            h.engine.dispose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# CASE 7A & 7B: Answer already complete just before restart, not yet shown:
# 7A: Planned restart (generation lost -> can_reattach=False) -> Turn marked FAILED,
#     completed answer in OpenCode is LOST!
# 7B: Surviving generation + legacy poll without delivery_start_attempt_id (upgrade
#     from older release) -> last_completed_is_terminal=True but session_still_active=False
#     -> _retire_live_missing_start_poll deletes active_poll, LOSES completed answer,
#     AND leaves durable Turn active FOREVER!
# ---------------------------------------------------------------------------
def test_case7a_planned_restart_after_answer_complete_but_unshown_loses_answer_and_marks_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        session_id = "ses_c7a"
        turn_id = "turn_c7a"
        server = _FakeOpenCodeServer(
            "ocg_new_after_planned_restart",
            messages=[],
            status={"type": "idle"},
        )
        h = _build_real_stack(
            tmp_path,
            monkeypatch,
            session_id=session_id,
            server=server,
            can_reattach=False,  # planned restart stopped old generation
        )
        try:
            attempt_id = _seed_opencode_turn(
                h.engine,
                h.turns,
                session_id=session_id,
                turn_id=turn_id,
                delivery_id="del_c7a",
                native_turn_id="opencode:oc_7a:1",
            )
            # OpenCode HAD completed the answer in its persisted history before SIGTERM!
            server.messages = [
                _user_attempt_msg(attempt_id),
                {
                    "info": {
                        "id": "msg_done_before_sigterm",
                        "role": "assistant",
                        "finish": "stop",
                        "time": {"created": 2001, "completed": 2002},
                    },
                    "parts": [{"id": "prt_done", "type": "text", "text": "COMPLETED ANSWER BEFORE RESTART"}],
                },
            ]
            poll = _make_active_poll(
                oc_sid="oc_7a",
                session_id=session_id,
                generation_id="ocg_old_stopped",
                attempt_id=attempt_id,
                turn_id=turn_id,
            )
            h.sessions.add_active_poll(poll)

            assert await h.agent.restore_active_polls({"avibe"}) == 0
            with h.engine.connect() as conn:
                turn_after = delivery_store.get_turn(conn, turn_id)
            print(
                f"CASE7A: turn={turn_after['state']}/{turn_after['terminal_outcome']} "
                f"results={h.results} notices={[n['text'] for n in h.notices]}"
            )
            assert turn_after["state"] == "terminal"
            assert turn_after["terminal_outcome"] == "failed"
            assert h.results == []
        finally:
            h.engine.dispose()

    asyncio.run(_run())


def test_case7b_upgrade_legacy_poll_without_attempt_id_completed_before_kill_loses_answer_and_strands_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        session_id = "ses_c7b"
        turn_id = "turn_c7b"
        server = _FakeOpenCodeServer(
            "ocg_surviving",
            messages=[
                {"info": {"id": "msg_user_old", "role": "user", "time": {"created": 2000}}, "parts": [{"type": "text", "text": "hi"}]},
                {
                    "info": {
                        "id": "msg_done_before_kill",
                        "role": "assistant",
                        "finish": "stop",
                        "time": {"created": 2001, "completed": 2002},
                    },
                    "parts": [{"id": "prt_done", "type": "text", "text": "COMPLETED ANSWER LOST"}],
                },
            ],
            status={"type": "idle"},
        )
        h = _build_real_stack(tmp_path, monkeypatch, session_id=session_id, server=server, can_reattach=True)
        try:
            _seed_opencode_turn(
                h.engine,
                h.turns,
                session_id=session_id,
                turn_id=turn_id,
                delivery_id="del_c7b",
                native_turn_id="opencode:oc_7b:1",
            )
            # Legacy active_poll without delivery_start_attempt_id (or V1 server didn't echo client msg/prt IDs)
            poll = _make_active_poll(
                oc_sid="oc_7b",
                session_id=session_id,
                generation_id="ocg_surviving",
                attempt_id=None,
                turn_id=turn_id,
            )
            h.sessions.add_active_poll(poll)

            assert await h.agent.restore_active_polls({"avibe"}) == 0
            recovered = await h.turns.recover_durable_delivery_state(session_id, service_restart=True)
            with h.engine.connect() as conn:
                turn_after = delivery_store.get_turn(conn, turn_id)
            print(
                f"CASE7B: poll_after={h.sessions.get_active_poll('oc_7b')} "
                f"results={h.results} turn={turn_after['state']} recovered={recovered}"
            )
            assert h.sessions.get_active_poll("oc_7b") is None
            assert h.results == []
            assert turn_after["state"] == "active"
        finally:
            h.engine.dispose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# CASE 8: Verify KNOWN 0bead5fb bug is CLOSED (single restart budget across
# upgrade -> downgrade -> upgrade and stale 0bead5fb checkpoint keys).
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# CASE 9: OpenCode answers late / unreachable for 10 polls -> abort_session
# FAILS, yet _settle_poll_transport_failure still emits backend failure,
# terminalizes the Turn as failed, and starts queued work while OpenCode is
# still executing!
# ---------------------------------------------------------------------------
def test_case9_opencode_late_response_poll_failure_starts_queued_work_even_when_abort_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        session_id = "ses_c9"
        turn_id = "turn_c9"
        server = _FakeOpenCodeServer(
            "ocg_live",
            messages=[{"info": {"id": "msg_run", "role": "assistant", "time": {"created": 2001}}, "parts": []}],
            status={"type": "busy"},
            abort_ok=False,
            abort_exc=RuntimeError("opencode unreachable during abort"),
        )
        h = _build_real_stack(tmp_path, monkeypatch, session_id=session_id, server=server)
        try:
            attempt_id = _seed_opencode_turn(
                h.engine,
                h.turns,
                session_id=session_id,
                turn_id=turn_id,
                delivery_id="del_c9",
                native_turn_id="opencode:oc_c9:1",
            )
            queued = await h.turns.deliver(
                DeliveryRequest(session_id=session_id, priority="p3", content="queued next"),
                context=_make_context(session_id),
            )
            assert queued.state == "queued"

            poll = _make_active_poll(
                oc_sid="oc_c9",
                session_id=session_id,
                generation_id="ocg_live",
                attempt_id=attempt_id,
                turn_id=turn_id,
            )
            h.sessions.add_active_poll(poll)

            async def _dispatch_emit(context, message_type, text, **kwargs):
                output = kwargs.get("output")
                is_error = bool(kwargs.get("is_error"))
                if message_type == "result" and output is not None and output.completes_turn:
                    h.turns.on_terminal_result(
                        context,
                        is_error=is_error,
                        settled_by=output.settled_by,
                        terminal_evidence={"result_text": text, "settles_run": output.settles_run},
                    )
                    h.turns.on_terminal_delivery_complete(context)
                return "msg-fail"

            h.controller.emit_agent_message = _dispatch_emit
            monkeypatch.setattr(poll_loop_mod, "_POLL_FAILURE_SETTLE_LIMIT", 2)

            assert await h.agent.restore_active_polls({"avibe"}) == 1
            assert await h.turns.recover_durable_delivery_state(session_id, service_restart=True) == [session_id]

            # Now OpenCode stops responding to polls AND abort fails (command still running behind it).
            async def failing_list(_sid, _dir):
                raise asyncio.TimeoutError("opencode slow")

            server.list_messages = failing_list
            h.controller._delivery_recovery_complete.set()
            await asyncio.wait_for(
                asyncio.gather(*list(h.agent._active_requests.values())),
                timeout=3.0,
            )
            # Drain any scheduled successor task
            await asyncio.sleep(0.05)

            with h.engine.connect() as conn:
                t1 = delivery_store.get_turn(conn, turn_id)
                q = delivery_store.get_delivery(conn, str(queued.delivery_id))
            print(
                f"CASE9: turn1={t1['state']}/{t1['terminal_outcome']} abort_attempts={server.aborted} "
                f"queued_state={q['state']} started_successors={h.starts}"
            )
            assert t1["state"] == "terminal"
            assert t1["terminal_outcome"] == "failed"
            assert q["state"] == "claimed"
            assert [text for _tid, text in h.starts] == ["queued next"]
        finally:
            h.engine.dispose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# CASE 10: Sanity check — normal surviving OpenCode double restart right after
# the first with a queued message waiting behind finishes once without replay.
# ---------------------------------------------------------------------------
