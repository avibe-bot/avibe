"""Boundary tests for PR #5452 recovery: F3 (restored-poll ownership & bounded settlement) and F6 (V2 tool part name normalization)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

from config.v2_sessions import ActivePollInfo
from core.agent_output import ToolActivity, TurnEnd, TurnOutcome
from core.processing_indicator import ProcessingIndicatorService
from modules.agents.base import AgentRequest
from modules.agents.opencode import agent as agent_mod
from modules.agents.opencode import poll_loop as poll_loop_mod
from modules.agents.opencode.agent import (
    OpenCodeAgent,
    _OpenCodeSteerState,
    _SteeringAwareOpenCodeServer,
)
from modules.agents.opencode.message_processor import OpenCodeMessageProcessorMixin
from modules.agents.opencode.poll_loop import OpenCodePollLoop
from modules.agents.opencode.server import PROTOCOL_V1
from modules.agents.opencode.session import read_continuity_checkpoint, write_continuity_checkpoint
from modules.agents.opencode.v2_client import (
    PROTOCOL_V2,
    OpenCodeV2ServerClient,
    _normalize_v2_parts,
)
from modules.im import MessageContext
from tests.opencode_generation_fakes import FakeBinding, serve_opencode_agent
from tests.test_session_delivery_fsm import _fsm_schema_template, managers  # noqa: F401 -- fixture dependencies

ATTEMPT_ID = "atm_" + ("ab12cd34" * 4)
ATTEMPT_MSG_ID = "msg_" + ("ab12cd34" * 4)
ATTEMPT_PART_ID = "prt_" + ("ab12cd34" * 4)


@asynccontextmanager
async def _loopback_v2_client(
    routes: list[tuple[str, str, Any]],
    *,
    generation_id: str,
):
    app = web.Application()
    for method, path, handler in routes:
        app.router.add_route(method, path, handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    client = OpenCodeV2ServerClient(
        f"http://127.0.0.1:{port}",
        auth_secret="test-secret",
        generation_id=generation_id,
    )
    client.generation_id = generation_id
    client.active_run_sessions = set()
    client.wait_for_migration = AsyncMock()
    client.ensure_directory_ready = AsyncMock()
    client.is_healthy = AsyncMock(return_value=True)
    client.caller_context_binding_path = lambda: None  # type: ignore[method-assign]
    try:
        yield client
    finally:
        await client.close_http_session()
        await runner.cleanup()


def _make_poll(
    *,
    opencode_session_id: str = "oc_sess",
    base_session_id: str = "ses_wb",
    working_path: str = "/tmp/work",
    baseline_message_ids: list[str] | None = None,
    generation_id: str | None = "ocg_dead_original",
    attempt_id: str | None = ATTEMPT_ID,
    logical_turn_id: str | None = "turn_1",
) -> ActivePollInfo:
    indicator: dict[str, Any] = {
        "platform": "avibe",
        "channel_id": "c1",
        "user_id": "u1",
    }
    if generation_id is not None:
        indicator["opencode_generation_id"] = generation_id
    if attempt_id is not None:
        indicator["delivery_start_attempt_id"] = attempt_id
    if logical_turn_id is not None:
        indicator["opencode_native_steering"] = {
            "target_session_id": base_session_id,
            "logical_turn_id": logical_turn_id,
        }
    return ActivePollInfo(
        opencode_session_id=opencode_session_id,
        base_session_id=base_session_id,
        channel_id="c1",
        thread_id="t1",
        settings_key=f"avibe::{base_session_id}",
        working_path=working_path,
        platform="avibe",
        baseline_message_ids=list(baseline_message_ids or []),
        processing_indicator=indicator,
    )


def _build_restore_harness(
    polls: dict[str, ActivePollInfo],
    server: Any,
    monkeypatch: pytest.MonkeyPatch,
):
    removed: list[str] = []
    markers: dict[tuple[str, str, str, str], Any] = {}
    restore_running_calls: list[str] = []
    fail_turn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    not_written_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    results_emitted: list[tuple[str, dict[str, Any]]] = []
    failures_emitted: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    outputs_emitted: list[Any] = []
    marked_active: list[tuple[str, str]] = []
    marked_inactive: list[tuple[str, str]] = []

    async def _mark_active(sid: str) -> None:
        server.active_run_sessions.add(sid)
        marked_active.append((server.generation_id, sid))

    async def _mark_inactive(sid: str) -> None:
        server.active_run_sessions.discard(sid)
        marked_inactive.append((server.generation_id, sid))

    server.mark_run_active = _mark_active
    server.mark_run_inactive = _mark_inactive

    class _Sessions:
        def get_active_poll(self, session_id):
            return polls.get(session_id)

        def get_all_active_polls(self):
            return dict(polls)

        def update_active_poll_state(self, sid: str, **kw: Any) -> None:
            if sid in polls and "processing_indicator" in kw:
                polls[sid].processing_indicator = kw["processing_indicator"]

        def remove_active_poll(self, sid: str) -> None:
            polls.pop(sid, None)
            removed.append(sid)

        def get_agent_session_runtime_marker(self, sid, *, backend, native_session_id, key):
            return markers.get((sid, backend, native_session_id, key))

        def set_agent_session_runtime_marker(self, sid, *, backend, native_session_id, key, value):
            markers[(sid, backend, native_session_id, key)] = value

    sessions = _Sessions()
    agent = OpenCodeAgent.__new__(OpenCodeAgent)
    agent.name = "opencode"
    controller = SimpleNamespace(
        config=SimpleNamespace(language="en"),
        session_turns=SimpleNamespace(
            restore_running=lambda sid: restore_running_calls.append(sid),
            fail_restored_backend_turn=lambda *a, **k: fail_turn_calls.append((a, k)) or True,
            fail_restored_backend_turn_async=AsyncMock(
                side_effect=lambda *a, **k: fail_turn_calls.append((a, k)) or True
            ),
            reconcile_start_attempt_not_written=AsyncMock(side_effect=lambda *a, **k: not_written_calls.append((a, k)) or True),
        ),
        set_agent_status=lambda *_a, **_k: None,
        agent_service=SimpleNamespace(agents={"opencode": agent}, _turn_gates={}),
    )
    controller.processing_indicator = ProcessingIndicatorService(controller)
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
        get_agent_session_id=lambda _b: "ses_wb",
        set_agent_session_id=lambda *_a, **_k: None,
        list_all=lambda: dict(req_sessions),
    )
    agent._active_requests = {}
    agent._user_stopped_sessions = set()
    agent._steering_states = {}
    agent._restored_poll_servers = {}
    agent._settling_request_tasks = set()
    agent._restore_lock = asyncio.Lock()
    agent._polls_awaiting_restore = set()
    agent._pending_poll_deletes = {}
    agent._session_generations = {}
    agent.emit_result_message = AsyncMock(
        side_effect=lambda _ctx, txt, **kw: results_emitted.append((txt, kw))
    )
    agent._remove_ack_reaction = AsyncMock()

    monkeypatch.setattr(agent_mod, "bind_caller_context_session", lambda *_a, **_k: True)
    monkeypatch.setattr(agent_mod, "unbind_caller_context_session", lambda *_a, **_k: True)
    monkeypatch.setattr(
        poll_loop_mod,
        "emit_backend_failure",
        AsyncMock(side_effect=lambda *a, **k: failures_emitted.append((a, k))),
    )
    monkeypatch.setattr(
        poll_loop_mod,
        "emit_output",
        AsyncMock(side_effect=lambda _c, _ctx, out: outputs_emitted.append(out)),
    )
    monkeypatch.setattr(
        agent_mod,
        "emit_output",
        AsyncMock(side_effect=lambda _c, _ctx, out: outputs_emitted.append(out)),
    )
    monkeypatch.setattr(poll_loop_mod, "_POLL_INTERVAL_SECONDS", 0.02)

    runtime = serve_opencode_agent(agent, server)
    return SimpleNamespace(
        agent=agent,
        sessions=sessions,
        runtime=runtime,
        removed=removed,
        markers=markers,
        restore_running_calls=restore_running_calls,
        fail_turn_calls=fail_turn_calls,
        not_written_calls=not_written_calls,
        results_emitted=results_emitted,
        failures_emitted=failures_emitted,
        outputs_emitted=outputs_emitted,
        marked_active=marked_active,
        marked_inactive=marked_inactive,
    )


@pytest.mark.parametrize(
    "case_name,rows_asc",
    [
        (
            "written_user_input_only",
            [
                {
                    "id": "msg_prev",
                    "type": "assistant",
                    "finish": "stop",
                    "time": {"created": 1000, "completed": 1001},
                    "content": [{"type": "text", "text": "prev"}],
                },
                {
                    "id": ATTEMPT_MSG_ID,
                    "type": "user",
                    "time": {"created": 2000},
                    "text": "run task",
                    "metadata": {"avibeAttempt": ATTEMPT_ID},
                },
            ],
        ),
        (
            "in_progress_assistant",
            [
                {
                    "id": "msg_prev",
                    "type": "assistant",
                    "finish": "stop",
                    "time": {"created": 1000, "completed": 1001},
                    "content": [{"type": "text", "text": "prev"}],
                },
                {
                    "id": ATTEMPT_MSG_ID,
                    "type": "user",
                    "time": {"created": 2000},
                    "text": "run task",
                    "metadata": {"avibeAttempt": ATTEMPT_ID},
                },
                {
                    "id": "msg_asst_partial",
                    "type": "assistant",
                    "time": {"created": 2001},
                    "content": [{"type": "text", "text": "working..."}],
                },
            ],
        ),
        (
            "completed_tool_calls_without_final",
            [
                {
                    "id": "msg_prev",
                    "type": "assistant",
                    "finish": "stop",
                    "time": {"created": 1000, "completed": 1001},
                    "content": [{"type": "text", "text": "prev"}],
                },
                {
                    "id": ATTEMPT_MSG_ID,
                    "type": "user",
                    "time": {"created": 2000},
                    "text": "run task",
                    "metadata": {"avibeAttempt": ATTEMPT_ID},
                },
                {
                    "id": "msg_asst_tool",
                    "type": "assistant",
                    "finish": "tool-calls",
                    "time": {"created": 2001, "completed": 2002},
                    "content": [{"type": "tool", "id": "call_1", "name": "shell", "state": {"status": "completed"}}],
                },
            ],
        ),
        (
            "post_assistant_user_steer_without_reply",
            [
                {
                    "id": "msg_prev",
                    "type": "assistant",
                    "finish": "stop",
                    "time": {"created": 1000, "completed": 1001},
                    "content": [{"type": "text", "text": "prev"}],
                },
                {
                    "id": ATTEMPT_MSG_ID,
                    "type": "user",
                    "time": {"created": 2000},
                    "text": "run task",
                    "metadata": {"avibeAttempt": ATTEMPT_ID},
                },
                {
                    "id": "msg_asst_1",
                    "type": "assistant",
                    "finish": "stop",
                    "time": {"created": 2001, "completed": 2002},
                    "content": [{"type": "text", "text": "first"}],
                },
                {
                    "id": "msg_steer_user",
                    "type": "user",
                    "time": {"created": 2003},
                    "text": "actually do Y",
                },
            ],
        ),
    ],
)
def test_f3_dead_v2_generation_idle_replacement_settles_unfinished_readonly(
    case_name: str,
    rows_asc: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: When the original V2 generation is dead and the replacement is idle,
    any unfinished turn settles read-only to a bounded terminal failure without rewriting
    durable generation ownership, marking the replacement active, exposing steer targets,
    calling restore_running, or replaying the prompt.

    Regression: restore_active_polls unconditionally rewrote opencode_generation_id,
    marked the idle replacement active, exposed steer, and hung forever polling it.
    Gap: Existing restore tests did not exercise a lost generation with written user
    attempt or unfinished V2 state against an idle replacement server.
    """
    rows_desc = list(reversed(rows_asc))
    prompt_posts: list[Any] = []

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_lost/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_lost/inbox", lambda _r: web.json_response({"data": []})),
            ("POST", "/api/session/oc_lost/prompt", lambda _r: prompt_posts.append(1) or web.json_response({"ok": True})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id="oc_lost",
                baseline_message_ids=["msg_prev"],
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
                logical_turn_id="turn_lost_1",
            )
            polls = {"oc_lost": poll}
            h = _build_restore_harness(polls, client, monkeypatch)
            write_continuity_checkpoint(
                h.sessions, "ses_wb", "oc_lost", protocol=PROTOCOL_V2, last_completed_message_id="msg_prev"
            )

            restored = await h.agent.restore_active_polls()

            assert restored == 0, case_name
            assert poll.processing_indicator["opencode_generation_id"] == "ocg_dead_original", case_name
            assert h.marked_active == [], case_name
            assert h.restore_running_calls == [], case_name
            assert h.agent._session_generations == {}, case_name
            assert h.agent._steering_states == {}, case_name
            assert h.agent.additional_steer_targets("ses_wb") == [], case_name
            assert h.agent._active_requests == {}, case_name
            assert prompt_posts == [], case_name
            assert len(h.failures_emitted) == 1, case_name
            assert h.results_emitted == [], case_name
            assert len(h.fail_turn_calls) == 1, case_name
            assert h.fail_turn_calls[0][1]["reason"] == "original_generation_lost", case_name
            assert h.removed == ["oc_lost"], case_name
            assert all(b.released for b in h.runtime.bindings), case_name

    asyncio.run(_run())


@pytest.mark.parametrize("with_attempt_id", [True, False])
def test_f3_dead_v2_generation_idle_replacement_delivers_offline_completed_once(
    with_attempt_id: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: When the original V2 generation finished the turn while offline and
    exited, an idle replacement delivers the completed reply exactly once read-only
    without rewriting durable ownership, marking active, exposing steer, or calling
    restore_running.

    Regression: Read-only replacement classification must still deliver offline
    completions (both with and without delivery_start_attempt_id) and never duplicate.
    Gap: Existing offline-completion test used the same adopted generation_id.
    """
    rows_desc = [
        {
            "id": "msg_done",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 2001, "completed": 2002},
            "content": [{"type": "text", "text": "Offline completed reply"}],
        },
        {
            "id": ATTEMPT_MSG_ID,
            "type": "user",
            "time": {"created": 2000},
            "text": "run task",
            "metadata": {"avibeAttempt": ATTEMPT_ID},
        },
        {
            "id": "msg_prev",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 1000, "completed": 1001},
            "content": [{"type": "text", "text": "prev"}],
        },
    ]

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_done/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_done/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id="oc_done",
                baseline_message_ids=["msg_prev"],
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID if with_attempt_id else None,
                logical_turn_id="turn_done_1",
            )
            polls = {"oc_done": poll}
            h = _build_restore_harness(polls, client, monkeypatch)

            first = await h.agent.restore_active_polls()
            second = await h.agent.restore_active_polls()

            assert first == 0
            assert second == 0
            assert poll.processing_indicator["opencode_generation_id"] == "ocg_dead_original"
            assert h.marked_active == []
            assert h.restore_running_calls == []
            assert h.agent._session_generations == {}
            assert h.agent._steering_states == {}
            assert [txt for txt, _ in h.results_emitted] == ["Offline completed reply"]
            assert h.results_emitted[0][1]["output"].idempotency_key == "opencode-restored-result:oc_done:msg_done"
            assert h.failures_emitted == []
            assert h.not_written_calls == []
            assert h.removed == ["oc_done"]
            assert all(b.released for b in h.runtime.bindings)
            cp = read_continuity_checkpoint(h.sessions, "ses_wb", "oc_done", backend="opencode")
            assert cp is not None and cp["last_completed_message_id"] == "msg_done"

    asyncio.run(_run())


def test_f3_dead_v2_generation_idle_replacement_delivers_offline_error_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: An offline-completed assistant error on a lost generation is delivered
    once via emit_backend_failure read-only without rewriting ownership or marking active.

    Regression: Terminal assistant errors must be classified as completed-while-offline
    even if finish is absent or tool-calls, and delivered once.
    Gap: Offline error settlement on a replacement generation had no boundary coverage.
    """
    rows_desc = [
        {
            "id": "msg_err",
            "type": "assistant",
            "time": {"created": 2001, "completed": 2002},
            "error": {"name": "ProviderError", "data": {"message": "upstream 503"}},
            "content": [],
        },
        {
            "id": ATTEMPT_MSG_ID,
            "type": "user",
            "time": {"created": 2000},
            "text": "run task",
            "metadata": {"avibeAttempt": ATTEMPT_ID},
        },
    ]

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_err/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_err/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id="oc_err",
                baseline_message_ids=[],
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
            )
            polls = {"oc_err": poll}
            h = _build_restore_harness(polls, client, monkeypatch)

            assert await h.agent.restore_active_polls() == 0
            assert poll.processing_indicator["opencode_generation_id"] == "ocg_dead_original"
            assert h.marked_active == []
            assert h.results_emitted == []
            assert len(h.failures_emitted) == 1
            assert "upstream 503" in str(h.failures_emitted[0][0])
            assert h.removed == ["oc_err"]

    asyncio.run(_run())


def test_f3_dead_generation_replacement_unknown_status_defers_without_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: If a replacement server cannot read status/messages transiently,
    restore defers without rewriting durable ownership, marking active, exposing steer,
    or retiring the poll.

    Regression: Unknown status on a replacement must neither settle prematurely nor
    promote the replacement as owner.
    Gap: Replacement status-read failure path had no boundary test.
    """
    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_unk/message", lambda _r: web.json_response({"data": [], "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.Response(status=503, text="starting")),
            ("GET", "/api/session/oc_unk/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id="oc_unk",
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
            )
            polls = {"oc_unk": poll}
            h = _build_restore_harness(polls, client, monkeypatch)

            assert await h.agent.restore_active_polls() == 0
            assert poll.processing_indicator["opencode_generation_id"] == "ocg_dead_original"
            assert h.marked_active == []
            assert h.restore_running_calls == []
            assert h.removed == []
            assert h.agent._polls_awaiting_restore == {"oc_unk"}
            assert all(b.released for b in h.runtime.bindings)

    asyncio.run(_run())


def test_f3_v1_dead_generation_idle_replacement_and_adopted_live_v1_compatibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: V1 restoration preserves both: (1) read-only bounded settlement when
    the original V1 generation died and the replacement is idle, and (2) live polling
    with no false idle when the original V1 generation is still alive and busy.

    Regression: F3 changes must preserve V1 compatibility and never falsely mark a
    live busy adopted process idle.
    Gap: V1 dead-vs-live restoration parity after F3 was not covered.
    """
    class _FakeV1Server:
        protocol = PROTOCOL_V1

        def __init__(self, generation_id: str, messages: list[dict[str, Any]], status: dict[str, Any] | None) -> None:
            self.generation_id = generation_id
            self.active_run_sessions: set[str] = set()
            self.messages = messages
            self.status = status
            self.aborted: list[str] = []

        async def list_messages(self, _sid: str, _dir: str) -> list[dict[str, Any]]:
            return list(self.messages)

        async def get_session_status(self, _sid: str, _dir: str) -> dict[str, Any] | None:
            return self.status

        async def abort_session(self, sid: str, _dir: str) -> bool:
            self.aborted.append(sid)
            return True

        def caller_context_binding_path(self) -> None:
            return None

    async def _run() -> None:
        # 1) V1 dead generation + idle replacement + written user attempt -> read-only interrupted settlement.
        v1_dead_replacement = _FakeV1Server(
            "ocg_v1_fresh",
            [
                {
                    "info": {"id": "u_v1", "role": "user", "time": {}},
                    "parts": [{"id": ATTEMPT_PART_ID, "type": "text", "text": "hi"}],
                }
            ],
            {"type": "idle"},
        )
        poll_dead = _make_poll(
            opencode_session_id="oc_v1_dead",
            generation_id="ocg_v1_dead",
            attempt_id=ATTEMPT_ID,
            logical_turn_id="turn_v1_dead",
        )
        h_dead = _build_restore_harness({"oc_v1_dead": poll_dead}, v1_dead_replacement, monkeypatch)
        assert await h_dead.agent.restore_active_polls() == 0
        assert poll_dead.processing_indicator["opencode_generation_id"] == "ocg_v1_dead"
        assert h_dead.marked_active == []
        assert h_dead.restore_running_calls == []
        assert len(h_dead.failures_emitted) == 1
        assert h_dead.removed == ["oc_v1_dead"]

        # 2) V1 adopted live generation + busy status + user-only message -> live poll, no false idle, explicit stop works.
        v1_live = _FakeV1Server(
            "ocg_v1_live",
            [
                {
                    "info": {"id": "u_v1_live", "role": "user", "time": {}},
                    "parts": [{"id": ATTEMPT_PART_ID, "type": "text", "text": "still running"}],
                }
            ],
            {"type": "busy"},
        )
        poll_live = _make_poll(
            opencode_session_id="oc_v1_live",
            generation_id="ocg_v1_live",
            attempt_id=ATTEMPT_ID,
            logical_turn_id="turn_v1_live",
        )
        polls_live = {"oc_v1_live": poll_live}
        h_live = _build_restore_harness(polls_live, v1_live, monkeypatch)
        restored = await h_live.agent.restore_active_polls()
        assert restored == 1
        assert h_live.marked_active == [("ocg_v1_live", "oc_v1_live")]
        assert h_live.restore_running_calls == ["ses_wb"]
        assert len(h_live.agent.additional_steer_targets("ses_wb")) == 1
        assert h_live.failures_emitted == []
        assert h_live.removed == []

        # Explicit stop on the restored live V1 turn aborts the adopted server, retires the poll, and emits STOPPED.
        stop_req = AgentRequest(
            context=MessageContext(user_id="u1", channel_id="c1", platform="avibe"),
            message="/stop",
            user_message="/stop",
            working_path="/tmp/work",
            base_session_id="ses_wb",
            composite_session_id="avibe::ses_wb",
            session_key="avibe::ses_wb",
        )
        stopped = await h_live.agent.handle_stop(stop_req)
        assert stopped is True
        assert v1_live.aborted == ["oc_v1_live"]
        assert "oc_v1_live" in h_live.removed
        assert any(isinstance(o, TurnEnd) and o.outcome == TurnOutcome.STOPPED for o in h_live.outputs_emitted)
        # Subsequent restart restore sees no active poll.
        assert await h_live.agent.restore_active_polls() == 0

    asyncio.run(_run())


def test_f3_adopted_live_v2_idle_unfinished_reconciles_boundedly_without_hang(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: Even when the adopted original V2 process is still alive, if it is idle
    with written user input and no assistant reply, restore enters bounded idle
    reconciliation and terminates cleanly rather than polling forever.

    Regression: reconcile_after_message_ids was None when last_completed_assistant_index == -1
    and status was idle, causing an infinite poll loop on written-user-only sessions.
    Gap: Existing restore tests did not cover an adopted idle process with start_attempt_found
    and no assistant reply.
    """
    rows_desc = [
        {
            "id": ATTEMPT_MSG_ID,
            "type": "user",
            "time": {"created": 2000},
            "text": "run task",
            "metadata": {"avibeAttempt": ATTEMPT_ID},
        },
    ]

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_adopted_idle/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_adopted_idle/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_same") as client:
            poll = _make_poll(
                opencode_session_id="oc_adopted_idle",
                baseline_message_ids=[],
                generation_id="ocg_same",
                attempt_id=ATTEMPT_ID,
            )
            h = _build_restore_harness({"oc_adopted_idle": poll}, client, monkeypatch)

            restored = await h.agent.restore_active_polls()
            assert restored == 1
            task = h.agent._active_requests["ses_wb"]
            await asyncio.wait_for(task, timeout=2.0)
            assert len(h.failures_emitted) == 1
            assert "NativeSessionEndedBeforeResult" in str(h.failures_emitted[0][0])
            assert h.removed == ["oc_adopted_idle"]

    asyncio.run(_run())


def test_f3_force_stop_rebind_refuses_idle_replacement_without_execution_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: If a poll's generation is force-stopped before registration and
    _bind_restored_poll acquires an idle replacement for a lost owner, it must refuse
    to rewrite opencode_generation_id, release the binding, leave the poll awaiting
    restore, and never mark the replacement active.

    Regression: _bind_restored_poll unconditionally rewrote opencode_generation_id
    and marked the replacement active even when the replacement had no live execution.
    Gap: Existing force-stop rebind tests only ran against busy mock servers.
    """
    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_rebind/message", lambda _r: web.json_response({"data": [], "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_rebind/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id="oc_rebind",
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
            )
            h = _build_restore_harness({"oc_rebind": poll}, client, monkeypatch)
            stopped = FakeBinding(client)
            stopped.generation.stopped = True
            ready = asyncio.get_running_loop().create_future()

            await h.agent._run_restored_poll_loop_with_tracking(
                poll,
                generation_binding=stopped,
                restoration_ready=ready,
            )

            assert await ready is False
            assert poll.processing_indicator["opencode_generation_id"] == "ocg_dead_original"
            assert h.marked_active == []
            assert h.agent._polls_awaiting_restore == {"oc_rebind"}
            assert stopped.released is True
            assert all(b.released for b in h.runtime.bindings)

    asyncio.run(_run())


def test_f6_normalize_v2_parts_maps_name_to_tool_and_preserves_existing_tool() -> None:
    """Contract: _normalize_v2_parts populates part['tool'] from part['name'] on V2
    tool parts (with or without state), preserves explicit V1/existing tool values,
    and falls back to name when tool is blank.

    Regression: V2 tool parts only carry 'name' (e.g. 'shell', 'question'); omitting
    'tool' degraded live formatting to 'tool', silenced restored ToolActivity, and
    disabled the pending question tool guard.
    Gap: Existing V2 part normalization tests did not assert tool name propagation.
    """
    parts = _normalize_v2_parts(
        [
            {
                "type": "tool",
                "id": "call_shell",
                "name": "shell",
                "state": {"status": "complete", "input": {"command": "echo hi"}},
            },
            {
                "type": "tool",
                "id": "call_q",
                "name": "question",
            },
            {
                "type": "tool",
                "id": "call_v1",
                "tool": "bash",
                "name": "shell",
                "state": {"status": "failed"},
            },
            {
                "type": "tool",
                "id": "call_blank",
                "tool": "   ",
                "name": "read",
                "state": {"status": "done"},
            },
            {"type": "text", "text": "hello"},
        ]
    )

    assert parts[0]["tool"] == "shell"
    assert parts[0]["name"] == "shell"
    assert parts[0]["state"]["status"] == "completed"

    assert parts[1]["tool"] == "question"
    assert parts[1]["name"] == "question"

    assert parts[2]["tool"] == "bash"
    assert parts[2]["state"]["status"] == "error"

    assert parts[3]["tool"] == "read"
    assert parts[3]["state"]["status"] == "completed"

    assert "tool" not in parts[4]


def test_f6_v2_tool_name_flows_through_live_restored_poll_and_question_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: Normalized V2 tool parts deliver their real tool name ('shell',
    'question') to live run_prompt_poll formatting, restored run_restored_poll_loop
    ToolActivity events, and _SteeringAwareOpenCodeServer._has_pending_question_tool.

    Regression: Without central name->tool normalization in _normalize_v2_parts,
    live poll saw 'tool', restored poll emitted zero ToolActivity events, and
    _has_pending_question_tool returned False for V2 question calls.
    Gap: Poll loop and question guard were not exercised against V2 'name'-only tool parts.
    """
    rows_desc = [
        {
            "id": "msg_final",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 2002, "completed": 2003},
            "content": [{"type": "text", "text": "all done"}],
        },
        {
            "id": "msg_tool",
            "type": "assistant",
            "finish": "tool-calls",
            "time": {"created": 2000, "completed": 2001},
            "content": [
                {
                    "type": "tool",
                    "id": "call_1",
                    "name": "shell",
                    "state": {"status": "complete", "input": {"command": "echo hi"}},
                }
            ],
        },
    ]

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_tool/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_tool/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_v2_tool") as client:
            formatter_names: list[str] = []
            restored_activities: list[str] = []

            class _FakeAgent(OpenCodeMessageProcessorMixin):
                def __init__(self) -> None:
                    self.controller = SimpleNamespace(config=SimpleNamespace(language="en"))
                    self.controller.processing_indicator = ProcessingIndicatorService(self.controller)
                    self.sessions = SimpleNamespace(update_active_poll_state=lambda *_a, **_k: None)

                def _get_formatter(self, _ctx):
                    def fmt(name: str, inp: dict[str, Any], **_kw: Any) -> str:
                        formatter_names.append(name)
                        return f"{name}({inp})"

                    return SimpleNamespace(format_toolcall=fmt)

                async def emit_result_message(self, *_a: Any, **_k: Any) -> None:
                    return None

                async def _remove_ack_reaction(self, *_a: Any, **_k: Any) -> None:
                    return None

            fake_agent = _FakeAgent()
            loop = OpenCodePollLoop(fake_agent)
            monkeypatch.setattr(poll_loop_mod, "_POLL_INTERVAL_SECONDS", 0.01)

            # 1) Live poll loop
            monkeypatch.setattr(
                poll_loop_mod,
                "emit_output",
                AsyncMock(return_value=SimpleNamespace(delivered=True)),
            )
            req = SimpleNamespace(
                context=MessageContext(user_id="u1", channel_id="c1", platform="slack"),
                working_path="/tmp/work",
                base_session_id="b1",
            )
            await loop.run_prompt_poll(
                req,
                client,
                "oc_tool",
                model_dict={"providerID": "openai", "modelID": "gpt-test"},
                reasoning_effort=None,
                baseline_message_ids=set(),
            )
            assert formatter_names == ["shell"]

            # 2) Restored poll loop
            monkeypatch.setattr(
                poll_loop_mod,
                "emit_output",
                AsyncMock(
                    side_effect=lambda _c, _ctx, out: (
                        restored_activities.append(out.text)
                        if isinstance(out, ToolActivity)
                        else SimpleNamespace(delivered=True)
                    )
                ),
            )
            poll_info = ActivePollInfo(
                opencode_session_id="oc_tool",
                base_session_id="b1",
                channel_id="c1",
                thread_id="t1",
                settings_key="k1",
                working_path="/tmp/work",
                platform="slack",
            )
            await loop.run_restored_poll_loop(poll_info, client)
            assert restored_activities == ["`shell`: `echo hi`"]

            # 3) Pending question tool guard
            v2_question_parts = _normalize_v2_parts(
                [{"type": "tool", "id": "call_q1", "name": "question", "state": {"status": "running", "input": {}}}]
            )
            wrapper = _SteeringAwareOpenCodeServer(
                client,
                _OpenCodeSteerState(
                    task=asyncio.current_task(),  # type: ignore[arg-type]
                    base_session_id="b1",
                    target_session_id="s1",
                    logical_turn_id="t1",
                    native_session_id="oc_tool",
                    directory="/tmp/work",
                    agent="build",
                    model=None,
                    reasoning_effort=None,
                    system=None,
                    baseline_message_ids=set(),
                ),
            )
            assert wrapper._has_pending_question_tool(
                [{"info": {"id": "msg_q", "role": "assistant"}, "parts": v2_question_parts}]
            ) is True

    asyncio.run(_run())


def test_f3_baseline_unfinished_assistant_does_not_block_offline_completed_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: An unfinished baseline assistant from an earlier interrupted turn
    must not set has_in_progress and block read-only delivery of a completed current
    turn on an idle replacement generation.

    Regression: Checking time.completed before baseline_message_ids membership let a
    historical incomplete baseline assistant misclassify a completed reply as interrupted.
    Gap: Existing offline-completed test had only completed baseline messages.
    """
    rows_desc = [
        {
            "id": "msg_curr_done",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 2001, "completed": 2002},
            "content": [{"type": "text", "text": "Current completed reply"}],
        },
        {
            "id": ATTEMPT_MSG_ID,
            "type": "user",
            "time": {"created": 2000},
            "text": "new prompt",
            "metadata": {"avibeAttempt": ATTEMPT_ID},
        },
        {
            "id": "msg_prev_unfinished",
            "type": "assistant",
            "time": {"created": 1000},
            "content": [{"type": "text", "text": "abandoned partial"}],
        },
    ]

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_base_partial/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_base_partial/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id="oc_base_partial",
                baseline_message_ids=["msg_prev_unfinished"],
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
            )
            h = _build_restore_harness({"oc_base_partial": poll}, client, monkeypatch)

            assert await h.agent.restore_active_polls() == 0
            assert [txt for txt, _ in h.results_emitted] == ["Current completed reply"]
            assert h.failures_emitted == []
            assert h.removed == ["oc_base_partial"]

    asyncio.run(_run())


def test_f3_interrupted_failure_id_scopes_to_turn_or_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: Separate interrupted turns on the same native OpenCode session emit
    distinct failure_ids scoped to logical_turn_id (or delivery_start_attempt_id),
    while retries of the same interrupted turn keep the same failure_id.

    Regression: Using lost-generation:{session_id} caused MessageOutput idempotency
    to suppress a second interruption notice on the same native session.
    Gap: Existing interruption tests only checked failure count, not per-turn failure_id.
    """
    rows_desc = [
        {
            "id": ATTEMPT_MSG_ID,
            "type": "user",
            "time": {"created": 2000},
            "text": "run task",
            "metadata": {"avibeAttempt": ATTEMPT_ID},
        },
    ]

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_shared/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_shared/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll_t1 = _make_poll(
                opencode_session_id="oc_shared",
                generation_id="ocg_dead_1",
                attempt_id=ATTEMPT_ID,
                logical_turn_id="turn_interrupted_1",
            )
            h1 = _build_restore_harness({"oc_shared": poll_t1}, client, monkeypatch)
            await h1.agent.restore_active_polls()
            fid_1 = h1.failures_emitted[0][1]["failure_id"]

            poll_t2 = _make_poll(
                opencode_session_id="oc_shared",
                generation_id="ocg_dead_2",
                attempt_id=ATTEMPT_ID,
                logical_turn_id="turn_interrupted_2",
            )
            h2 = _build_restore_harness({"oc_shared": poll_t2}, client, monkeypatch)
            await h2.agent.restore_active_polls()
            fid_2 = h2.failures_emitted[0][1]["failure_id"]

            poll_attempt_only = _make_poll(
                opencode_session_id="oc_shared",
                generation_id="ocg_dead_3",
                attempt_id=ATTEMPT_ID,
                logical_turn_id=None,
            )
            h3 = _build_restore_harness({"oc_shared": poll_attempt_only}, client, monkeypatch)
            await h3.agent.restore_active_polls()
            fid_3 = h3.failures_emitted[0][1]["failure_id"]

            assert fid_1 == "lost-generation:oc_shared:turn_interrupted_1"
            assert fid_2 == "lost-generation:oc_shared:turn_interrupted_2"
            assert fid_3 == f"lost-generation:oc_shared:{ATTEMPT_ID}"
            assert len({fid_1, fid_2, fid_3}) == 3

    asyncio.run(_run())


def test_f3_offline_completed_reconciles_unaccepted_start_before_retiring_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: When the controller crashed before persisting start acceptance on a
    durable Turn and the original OpenCode generation completed the reply offline,
    read-only restoration reconciles start acceptance (without assigning execution
    ownership to the replacement) before delivering the reply, and preserves the poll
    if start acceptance or durable terminal settlement cannot be confirmed.

    Regression: Retiring the poll before confirming durable start acceptance and
    terminal settlement caused _terminalize_durable_turn to reject with
    start_acceptance_unproven and strand the durable Turn.
    Gap: Existing offline-completed tests used a stub session_turns without durable
    start-acceptance or terminal-settlement checks.
    """
    rows_desc = [
        {
            "id": "msg_done",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 2001, "completed": 2002},
            "content": [{"type": "text", "text": "Offline answer"}],
        },
        {
            "id": ATTEMPT_MSG_ID,
            "type": "user",
            "time": {"created": 2000},
            "text": "run task",
            "metadata": {"avibeAttempt": ATTEMPT_ID},
        },
    ]

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_unacc/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_unacc/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            # Case 1: schedule_native_start succeeds and durable Turn transitions starting -> active -> completed.
            durable_state = {"state": "starting", "start_receipt_outcome": None}
            start_calls: list[dict[str, Any]] = []

            poll = _make_poll(
                opencode_session_id="oc_unacc",
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
                logical_turn_id="turn_unacc_1",
            )
            h = _build_restore_harness({"oc_unacc": poll}, client, monkeypatch)

            def _schedule_start(ctx, *, backend, runtime_key, runtime_turn_id):
                start_calls.append(
                    {"ctx": ctx, "backend": backend, "runtime_key": runtime_key, "runtime_turn_id": runtime_turn_id}
                )
                durable_state["state"] = "active"
                durable_state["start_receipt_outcome"] = "accepted"
                return None

            async def _read_status(_turn_id: str):
                return (durable_state["state"], durable_state["start_receipt_outcome"])

            async def _emit_and_terminalize(_ctx, txt, **kw):
                assert durable_state["start_receipt_outcome"] == "accepted"
                h.results_emitted.append((txt, kw))
                durable_state["state"] = "completed"

            h.agent.controller.session_turns.schedule_native_start = _schedule_start
            h.agent._read_durable_turn_status = _read_status  # type: ignore[method-assign]
            h.agent.emit_result_message = _emit_and_terminalize  # type: ignore[method-assign]

            assert await h.agent.restore_active_polls() == 0
            assert len(start_calls) == 1
            assert start_calls[0]["backend"] == "opencode"
            assert start_calls[0]["runtime_turn_id"] == "oc_unacc"
            assert [txt for txt, _ in h.results_emitted] == ["Offline answer"]
            assert h.removed == ["oc_unacc"]
            assert poll.processing_indicator["opencode_generation_id"] == "ocg_dead_original"
            assert h.marked_active == []
            assert h.agent._steering_states == {}

            # Case 2: start acceptance stays unproven -> defers without delivering or deleting poll.
            poll2 = _make_poll(
                opencode_session_id="oc_unacc",
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
                logical_turn_id="turn_unacc_2",
            )
            h2 = _build_restore_harness({"oc_unacc": poll2}, client, monkeypatch)
            h2.agent.controller.session_turns.schedule_native_start = lambda *_a, **_k: None
            h2.agent._read_durable_turn_status = AsyncMock(return_value=("starting", None))  # type: ignore[method-assign]

            assert await h2.agent.restore_active_polls() == 0
            assert h2.results_emitted == []
            assert h2.removed == []
            assert h2.agent._polls_awaiting_restore == {"oc_unacc"}

            # Case 3: durable Turn remains active after delivery -> poll is preserved instead of deleted.
            poll3 = _make_poll(
                opencode_session_id="oc_unacc",
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
                logical_turn_id="turn_unacc_3",
            )
            h3 = _build_restore_harness({"oc_unacc": poll3}, client, monkeypatch)
            h3.agent.controller.session_turns.schedule_native_start = lambda *_a, **_k: None
            h3.agent._read_durable_turn_status = AsyncMock(return_value=("active", "accepted"))  # type: ignore[method-assign]

            assert await h3.agent.restore_active_polls() == 0
            assert [txt for txt, _ in h3.results_emitted] == ["Offline answer"]
            assert h3.removed == []
            assert h3.agent._polls_awaiting_restore == {"oc_unacc"}

    asyncio.run(_run())


def test_f3_read_durable_turn_status_runs_schema_check_off_event_loop() -> None:
    """Contract: _read_durable_turn_status executes _durable_schema_available() inside
    the worker thread (asyncio.to_thread) so synchronous SQLite reflection/lock waits
    cannot stall the controller asyncio event loop.

    Regression: Calling schema_available() before asyncio.to_thread ran synchronous
    SQLite connection + dialect.has_table calls on the controller loop.
    Gap: Existing restore tests stubbed _read_durable_turn_status directly.
    """
    import threading
    import time

    main_thread = threading.current_thread()
    schema_threads: list[threading.Thread] = []
    ticks = 0

    def _slow_schema_check() -> bool:
        schema_threads.append(threading.current_thread())
        time.sleep(0.12)
        return False

    agent = OpenCodeAgent.__new__(OpenCodeAgent)
    agent.controller = SimpleNamespace(
        session_turns=SimpleNamespace(
            _durable_schema_available=_slow_schema_check,
            _sqlite_engine=lambda: None,
        )
    )

    async def _run() -> None:
        nonlocal ticks

        async def _ticker() -> None:
            nonlocal ticks
            for _ in range(4):
                await asyncio.sleep(0.02)
                ticks += 1

        read_task = asyncio.create_task(agent._read_durable_turn_status("turn_slow_1"))
        tick_task = asyncio.create_task(_ticker())
        result, _ = await asyncio.gather(read_task, tick_task)
        assert result is None

    asyncio.run(_run())
    assert len(schema_threads) == 1
    assert schema_threads[0] is not main_thread
    assert ticks == 4


@pytest.mark.parametrize("case", ["interrupted", "missing", "empty_upgrade", "accepted", "inbox_failure", "late_input", "late_receipt", "successor"])
def test_f3_restore_nonblocking_under_sqlite_write_contention_and_preserves_poll_on_error(
    case: str,
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: Both missing-start and interrupted settlement use a pending terminal
    (nonblocking _try_reserve_write_lock + async retry with abandon_unaccepted_start=True)
    so a competing SQLite BEGIN IMMEDIATE lock never stalls the controller event loop,
    awaits actual durable terminal outcome before removing the active poll, and preserves
    the poll if durable terminalization fails.

    Regression: Calling synchronous fail_restored_backend_turn on the controller loop
    blocked up to busy_timeout (5s) under SQLite write contention and still removed the
    active poll even when durable terminalization raised.
    Gap: An absent first message bypasses interrupted settlement entirely.
    """
    # An unavailable baseline alone cannot distinguish a pre-write crash
    # from a delayed publication, stale owner or accepted request.
    missing = case != "interrupted"
    import sqlite3
    import threading
    import time

    from sqlalchemy import update
    from storage import message_deliveries as delivery_store
    from storage.models import agent_sessions

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id = "turn_contend_1"

    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == session_id)
            .values(agent_name="opencode", agent_backend="opencode", workdir="/tmp/work")
        )
        delivery = delivery_store.insert_delivery(
            conn,
            delivery_id="del_contend_1",
            session_id=session_id,
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id=session_id,
                platform="avibe",
                author="user",
                source="human",
                text="run task",
            ),
            dispatch_text="run task",
        )
        claimed = session_turns._claim_start_batch(
            conn,
            owner=SimpleNamespace(
                session_id=session_id,
                backend="opencode",
                session_anchor=session_id,
                workdir="/tmp/work",
                admitted=True,
                identity=None,
            ),
            turn_id=turn_id,
            session_id=session_id,
            backend="opencode",
            deliveries=[delivery],
            dispatch_text="run task",
        )
        assert claimed is not None
        attempt = delivery_store.get_turn(conn, turn_id)["start_attempt_id"]

    rows_desc = [] if missing else [
        {
            "id": ATTEMPT_MSG_ID,
            "type": "user",
            "time": {"created": 2000},
            "text": "run task",
            "metadata": {"avibeAttempt": ATTEMPT_ID},
        },
    ]

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_contend/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_contend/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id="oc_contend",
                base_session_id=session_id,
                generation_id="ocg_dead_original",
                attempt_id=attempt if missing else ATTEMPT_ID,
                logical_turn_id=turn_id,
            )
            if case not in {"missing", "interrupted"}:
                poll.processing_indicator.update(opencode_protocol=PROTOCOL_V1, opencode_baseline_unavailable=True)
            h = _build_restore_harness({"oc_contend": poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )

            if case in {"accepted", "inbox_failure", "late_input", "late_receipt", "successor"}:
                if case == "accepted":
                    assert await h.agent._reconcile_readonly_start_acceptance(
                        poll, logical_turn_id=turn_id, start_attempt_id=attempt, start_attempt_found=True,
                    )
                elif case == "successor":
                    h.sessions.get_active_poll = lambda sid: _make_poll(
                        opencode_session_id=sid, base_session_id=session_id, logical_turn_id="successor",
                    )
                else:
                    original_inbox = client.list_pending_inbox_items
                    reads = 0

                    async def inbox(*args):
                        nonlocal reads
                        reads += 1
                        if reads == 2:
                            if case == "inbox_failure":
                                raise TimeoutError("incomplete inbox")
                            if case == "late_receipt":
                                with engine.begin() as conn:
                                    current = delivery_store.get_turn(conn, turn_id)
                                    assert delivery_store.mark_start_unknown(
                                        conn, turn_id, expected_version=current["version"], receipt={"reason": "lost_ack"},
                                    )
                            else:
                                rows_desc.append({"type": "user", "id": "msg_" + attempt[4:], "text": "run task"})
                        return await original_inbox(*args)

                    client.list_pending_inbox_items = inbox
                assert await h.agent.restore_active_polls() == 0
                with engine.connect() as conn:
                    saved = delivery_store.get_delivery(conn, "del_contend_1")
                    assert saved["state"] == ("accepted" if case == "accepted" else "claimed")
                if case != "accepted":
                    assert not h.removed and not h.failures_emitted
                assert not _starts
                return

            db_path = engine.url.database
            lock_held = threading.Event()
            tick_ms: list[float] = []
            locker_holder: list[threading.Thread] = []

            def _hold_write_lock() -> None:
                raw = sqlite3.connect(db_path)
                try:
                    raw.execute("BEGIN IMMEDIATE")
                    lock_held.set()
                    time.sleep(0.35)
                    raw.rollback()
                finally:
                    raw.close()

            def _contend() -> None:
                locker = threading.Thread(target=_hold_write_lock, daemon=True)
                locker.start()
                locker_holder.append(locker)
                assert lock_held.wait(timeout=2.0)
                loop = asyncio.get_running_loop()
                started = time.monotonic()
                loop.call_later(0.02, lambda: tick_ms.append((time.monotonic() - started) * 1000.0))

            if missing:
                retire = h.agent._retire_missing_restored_poll

                async def _contend_then_retire(*args: Any, **kwargs: Any) -> bool:
                    _contend()
                    return await retire(*args, **kwargs)

                monkeypatch.setattr(h.agent, "_retire_missing_restored_poll", _contend_then_retire)
            else:
                settle = h.agent._poll_loop.settle_restored_readonly_interrupted

                async def _settle_then_contend(*args: Any, **kwargs: Any) -> bool:
                    result = await settle(*args, **kwargs)
                    _contend()
                    return result

                monkeypatch.setattr(h.agent._poll_loop, "settle_restored_readonly_interrupted", _settle_then_contend)

            restored = await h.agent.restore_active_polls()
            for t in locker_holder:
                await asyncio.to_thread(t.join, timeout=2.0)

            assert restored == 0
            assert len(tick_ms) == 1
            assert tick_ms[0] < 200.0, f"controller loop stalled for {tick_ms[0]:.1f}ms under SQLite contention"
            assert h.removed == ["oc_contend"]
            assert len(h.failures_emitted) == (0 if missing else 1)

            with engine.connect() as conn:
                final_turn = delivery_store.get_turn(conn, turn_id)
                final_deliveries = delivery_store.initial_deliveries_for_turn(conn, turn_id)
            assert final_turn is not None
            if missing:
                assert final_turn["state"] == "terminal"
                assert final_turn["terminal_outcome"] == "not_written"
                with engine.connect() as conn:
                    assert delivery_store.get_delivery(conn, "del_contend_1")["state"] == "queued"
                return
            assert final_turn["start_receipt_outcome"] == "accepted"
            assert final_turn["native_turn_id"] is None
            assert final_turn["state"] == "terminal"
            assert final_turn["terminal_outcome"] == "failed"
            assert all(row["state"] == "accepted" and bool(row.get("message_id")) for row in final_deliveries)

            # Error path: if fail_restored_backend_turn_async raises, preserve poll instead of dropping it.
            poll_err = _make_poll(
                opencode_session_id="oc_contend",
                base_session_id=session_id,
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
                logical_turn_id="turn_fail_err",
            )
            h_err = _build_restore_harness({"oc_contend": poll_err}, client, monkeypatch)
            h_err.agent.controller.session_turns.fail_restored_backend_turn_async = AsyncMock(
                side_effect=RuntimeError("durable terminal completion is unresolved")
            )

            assert await h_err.agent.restore_active_polls() == 0
            assert h_err.removed == []
            assert h_err.agent._polls_awaiting_restore == {"oc_contend"}

    asyncio.run(_run())


@pytest.mark.parametrize("mode", ["completed", "interrupted"])
def test_f3_readonly_remove_active_poll_runs_off_event_loop_and_lands_on_cancel(
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: Read-only completed and interrupted restore cleanup execute
    sessions.remove_active_poll off the controller asyncio loop via land_step so a
    contended SQLite DELETE cannot stall the loop and cancellation waits for the
    started delete to land instead of detaching it.

    Regression: Calling self.sessions.remove_active_poll(session_id) synchronously on
    the controller loop stalled the loop up to busy_timeout under SQLite contention.
    Gap: Existing restore tests used an instant in-memory remove_active_poll stub.
    """
    import threading
    import time

    main_thread = threading.current_thread()
    rows_desc = (
        [
            {
                "id": "msg_done_offloop",
                "type": "assistant",
                "finish": "stop",
                "time": {"created": 2001, "completed": 2002},
                "content": [{"type": "text", "text": "Done off-loop"}],
            },
            {
                "id": ATTEMPT_MSG_ID,
                "type": "user",
                "time": {"created": 2000},
                "text": "run task",
                "metadata": {"avibeAttempt": ATTEMPT_ID},
            },
        ]
        if mode == "completed"
        else [
            {
                "id": ATTEMPT_MSG_ID,
                "type": "user",
                "time": {"created": 2000},
                "text": "run task",
                "metadata": {"avibeAttempt": ATTEMPT_ID},
            },
        ]
    )

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_del/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_del/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id="oc_del",
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
                logical_turn_id=f"turn_del_{mode}",
            )
            polls = {"oc_del": poll}
            h = _build_restore_harness(polls, client, monkeypatch)

            remove_threads: list[threading.Thread] = []
            delete_started = threading.Event()
            delete_finished = threading.Event()
            orig_remove = h.sessions.remove_active_poll

            def _slow_remove(sid: str) -> None:
                remove_threads.append(threading.current_thread())
                delete_started.set()
                time.sleep(0.15)
                orig_remove(sid)
                delete_finished.set()

            h.sessions.remove_active_poll = _slow_remove  # type: ignore[method-assign]

            loop = asyncio.get_running_loop()
            ticks = 0

            async def _ticker() -> None:
                nonlocal ticks
                for _ in range(5):
                    await asyncio.sleep(0.02)
                    ticks += 1

            restore_task = asyncio.create_task(h.agent.restore_active_polls())
            tick_task = asyncio.create_task(_ticker())
            restored, _ = await asyncio.gather(restore_task, tick_task)

            assert restored == 0
            assert len(remove_threads) == 1
            assert remove_threads[0] is not main_thread
            assert ticks == 5
            assert h.removed == ["oc_del"]

            # Also verify land_step waits for an in-flight delete to finish on cancellation.
            delete_started.clear()
            delete_finished.clear()
            polls["oc_del_cancel"] = poll
            cancel_task = asyncio.create_task(h.agent._remove_active_poll_off_loop("oc_del_cancel"))
            for _ in range(50):
                if delete_started.is_set():
                    break
                await asyncio.sleep(0.005)
            assert delete_started.is_set()
            cancel_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancel_task
            assert delete_finished.is_set()
            assert "oc_del_cancel" in h.removed

    asyncio.run(_run())


def test_f3_readonly_settlement_fences_successor_until_poll_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: Read-only settlement holds the per-session lock across delivery,
    acknowledgement cleanup, durable confirmation, and off-loop poll deletion so a
    successor Turn admitted by terminal delivery waits for cleanup and never has its
    newly persisted active poll deleted.

    Regression: Without holding the session lock, _resume_delivered_terminal could
    start a successor on the same native session before remove_active_poll ran, and
    unconditional poll deletion wiped the successor's poll.
    Gap: Existing read-only settlement tests did not trigger a concurrent successor
    during terminal delivery.
    """
    rows_desc = [
        {
            "id": "msg_done_succ",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 2001, "completed": 2002},
            "content": [{"type": "text", "text": "Done before successor"}],
        },
        {
            "id": ATTEMPT_MSG_ID,
            "type": "user",
            "time": {"created": 2000},
            "text": "run task",
            "metadata": {"avibeAttempt": ATTEMPT_ID},
        },
    ]

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_succ/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_succ/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            old_poll = _make_poll(
                opencode_session_id="oc_succ",
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
                logical_turn_id="turn_old",
            )
            successor_poll = _make_poll(
                opencode_session_id="oc_succ",
                generation_id="ocg_fresh_replacement",
                attempt_id="atm_" + ("ef56ab78" * 4),
                logical_turn_id="turn_successor",
            )
            polls = {"oc_succ": old_poll}
            h = _build_restore_harness(polls, client, monkeypatch)
            events: list[str] = []
            successor_tasks: list[asyncio.Task[None]] = []

            async def _successor_start() -> None:
                lock = h.agent._session_manager.get_session_lock("ses_wb")
                async with lock:
                    events.append("successor_persisted_poll")
                    polls["oc_succ"] = successor_poll

            orig_remove = h.sessions.remove_active_poll

            def _tracked_remove(sid: str) -> None:
                events.append("old_poll_removed")
                orig_remove(sid)

            h.sessions.remove_active_poll = _tracked_remove  # type: ignore[method-assign]

            async def _emit_and_trigger_successor(_ctx, txt, **kw):
                events.append("old_result_emitted")
                h.results_emitted.append((txt, kw))
                successor_tasks.append(asyncio.create_task(_successor_start()))
                await asyncio.sleep(0.02)

            h.agent.emit_result_message = _emit_and_trigger_successor  # type: ignore[method-assign]

            assert await h.agent.restore_active_polls() == 0
            assert len(successor_tasks) == 1
            await successor_tasks[0]

            assert events == ["old_result_emitted", "old_poll_removed", "successor_persisted_poll"]
            assert polls.get("oc_succ") is successor_poll

    asyncio.run(_run())


@pytest.mark.parametrize("mode", ["completed", "interrupted"])
def test_f3_readonly_settlement_reconciles_unresolved_steer_before_retiring_poll(
    mode: str,
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: Before retiring a read-only completed or interrupted Turn on an idle
    replacement, restore reconciles unresolved steering/reconciling_steer deliveries
    from native message history, materializing proven accepted steers into the Avibe
    transcript without assigning execution ownership to the replacement.

    Regression: _terminalize_durable_turn leaves steering/reconciling_steer rows
    untouched, and retiring the poll without reconciling them caused subsequent
    _recover_steer_attempts to see reconciliation_target_unavailable and fence queued work.
    Gap: Existing F3 tests did not seed unresolved durable steer deliveries.
    """
    from sqlalchemy import update
    from storage import message_deliveries as delivery_store
    from storage.models import agent_sessions

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id = f"turn_steer_{mode}"
    steer_attempt_id = "atm_" + ("99887766" * 4)
    steer_msg_id = "msg_" + ("99887766" * 4)

    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == session_id)
            .values(agent_name="opencode", agent_backend="opencode", workdir="/tmp/work")
        )
        initial_delivery = delivery_store.insert_delivery(
            conn,
            delivery_id=f"del_init_{mode}",
            session_id=session_id,
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id=session_id,
                platform="avibe",
                author="user",
                source="human",
                text="initial task",
            ),
            dispatch_text="initial task",
        )
        claimed = session_turns._claim_start_batch(
            conn,
            owner=SimpleNamespace(
                session_id=session_id,
                backend="opencode",
                session_anchor=session_id,
                workdir="/tmp/work",
                admitted=True,
                identity=None,
            ),
            turn_id=turn_id,
            session_id=session_id,
            backend="opencode",
            deliveries=[initial_delivery],
            dispatch_text="initial task",
        )
        assert claimed is not None
        steer_delivery = delivery_store.insert_delivery(
            conn,
            delivery_id=f"del_steer_{mode}",
            session_id=session_id,
            priority="p3",
            state="steering",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id=session_id,
                platform="avibe",
                author="user",
                source="human",
                text="follow up steer",
            ),
            dispatch_text="follow up steer",
            current_attempt_id=steer_attempt_id,
            current_attempt_kind="steer",
            current_target_turn_id=turn_id,
            current_expected_native_turn_id=f"opencode:oc_steer_{mode}:ocg_dead_original",
        )
        assert steer_delivery["state"] == "steering"

    if mode == "completed":
        rows_desc = [
            {
                "id": "msg_asst_after_steer",
                "type": "assistant",
                "finish": "stop",
                "time": {"created": 3001, "completed": 3002},
                "content": [{"type": "text", "text": "Answered with steer"}],
            },
            {
                "id": steer_msg_id,
                "type": "user",
                "time": {"created": 2500},
                "text": "follow up steer",
                "metadata": {"avibeAttempt": steer_attempt_id},
            },
            {
                "id": ATTEMPT_MSG_ID,
                "type": "user",
                "time": {"created": 2000},
                "text": "initial task",
                "metadata": {"avibeAttempt": ATTEMPT_ID},
            },
        ]
    else:
        rows_desc = [
            {
                "id": steer_msg_id,
                "type": "user",
                "time": {"created": 2500},
                "text": "follow up steer",
                "metadata": {"avibeAttempt": steer_attempt_id},
            },
            {
                "id": ATTEMPT_MSG_ID,
                "type": "user",
                "time": {"created": 2000},
                "text": "initial task",
                "metadata": {"avibeAttempt": ATTEMPT_ID},
            },
        ]

    async def _run() -> None:
        oc_sid = f"oc_steer_{mode}"
        routes = [
            ("GET", f"/api/session/{oc_sid}/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", f"/api/session/{oc_sid}/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id=oc_sid,
                base_session_id=session_id,
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
                logical_turn_id=turn_id,
            )
            h = _build_restore_harness({oc_sid: poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )
            if mode == "completed":
                async def _emit_and_complete(_ctx, txt, **kw):
                    h.results_emitted.append((txt, kw))
                    session_turns._terminalize_durable_turn(
                        turn_id,
                        "completed",
                        settled_by="terminal_result",
                        evidence_kind="terminal_result",
                        evidence={"test": True},
                    )

                h.agent.emit_result_message = _emit_and_complete  # type: ignore[method-assign]

            assert await h.agent.restore_active_polls() == 0
            assert poll.processing_indicator["opencode_generation_id"] == "ocg_dead_original"
            assert h.marked_active == []
            assert h.agent._steering_states == {}
            assert h.removed == [oc_sid]

            with engine.connect() as conn:
                final_turn = delivery_store.get_turn(conn, turn_id)
                final_steer = delivery_store.get_delivery(conn, f"del_steer_{mode}")
                unresolved = [
                    row
                    for row in delivery_store.unresolved_deliveries(conn, session_id)
                    if row["state"] in {"steering", "reconciling_steer"}
                ]
            assert final_turn is not None
            assert final_turn["state"] == "terminal"
            assert final_turn["native_turn_id"] is None
            assert final_steer is not None
            assert final_steer["state"] == "accepted"
            assert bool(final_steer.get("message_id"))
            assert unresolved == []

    asyncio.run(_run())


def _notes_attachment(engine, tmp_path):
    from storage import media_service

    file = tmp_path / "notes.txt"
    file.write_text("keep me", encoding="utf-8")
    with engine.begin() as conn:
        token = media_service.register(conn, scope_id=None, session_id="ses_fsm", kind="file", source="user_upload",
                                       local_path=str(file), file_name=file.name, content_type="text/plain")
    return [{"name": file.name, "token": token}]


def _check_unconfirmed(engine, delivery_id, text, attachments):
    """MESSAGE-DELIVERY-101. A retired snapshot alone is invisible to the Web queue."""
    from storage import message_deliveries as store

    with engine.begin() as conn:
        rows = store.list_queued(conn, "ses_fsm", include_steering=True)
        unconfirmed = [row for row in rows if row.get("unconfirmed")]
        assert len(unconfirmed) == 1
        row = unconfirmed[0]
        assert row["id"] == delivery_id and row["text"] == text
        assert row["content"]["attachments"] == attachments
        assert store.dismiss_unconfirmed_steer(conn, store.get_delivery(conn, delivery_id))
    with engine.connect() as conn:
        assert not any(row["id"] == delivery_id for row in store.list_queued(conn, "ses_fsm", include_steering=True))
        assert store.get_delivery(conn, delivery_id)["state"] == "retired"


def _seed_durable_turn_with_steer(
    session_turns: Any,
    engine: Any,
    *,
    session_id: str,
    turn_id: str,
    oc_sid: str,
    init_delivery_id: str,
    steer_delivery_id: str,
    steer_attempt_id: str,
    steer_text: str,
    materialize_accepted: bool = False,
    attachments=None,
) -> None:
    """Seed one active OpenCode durable Turn with one steering delivery (or accepted steer)."""
    from sqlalchemy import update
    from storage import message_deliveries as delivery_store
    from storage.models import agent_sessions

    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == session_id)
            .values(agent_name="opencode", agent_backend="opencode", workdir="/tmp/work")
        )
        init_del = delivery_store.insert_delivery(
            conn,
            delivery_id=init_delivery_id,
            session_id=session_id,
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id=session_id,
                platform="avibe",
                author="user",
                source="human",
                text="initial task",
            ),
            dispatch_text="initial task",
        )
        assert session_turns._claim_start_batch(
            conn,
            owner=SimpleNamespace(
                session_id=session_id,
                backend="opencode",
                session_anchor=session_id,
                workdir="/tmp/work",
                admitted=True,
                identity=None,
            ),
            turn_id=turn_id,
            session_id=session_id,
            backend="opencode",
            deliveries=[init_del],
            dispatch_text="initial task",
        ) is not None
        delivery_store.insert_delivery(
            conn,
            delivery_id=steer_delivery_id,
            session_id=session_id,
            priority="p3",
            state="steering",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id=session_id,
                platform="avibe",
                author="user",
                source="user",
                content={"attachments": attachments or []},
                text=steer_text,
            ),
            dispatch_text=steer_text,
            current_attempt_id=steer_attempt_id,
            current_attempt_kind="steer",
            current_target_turn_id=turn_id,
            current_expected_native_turn_id=f"opencode:{oc_sid}:ocg_dead_original",
        )
        if materialize_accepted:
            accepted_rows = delivery_store.materialize_steer_acceptance(
                conn,
                leader_delivery_id=steer_delivery_id,
                expected_attempt_id=steer_attempt_id,
                turn_id=turn_id,
                evidence={"kind": "pre_crash_accepted"},
            )
            assert accepted_rows and accepted_rows[0]["state"] == "accepted"


@pytest.mark.parametrize("mode", ["completed", "interrupted"])
def test_f1a_dead_v2_unwritten_steer_requeues_without_deadlock(
    mode: str,
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: When the original V2 generation is gone and the idle replacement
    returns complete negative evidence (valid empty /inbox and complete /message
    without the steer attempt), an unwritten in-flight steer settles via NOT_ACTIVE
    into queued (not reconciling_steer deadlock), allowing offline-completed delivery
    or interrupted settlement to finish and retire the poll.

    Regression: _reconcile_readonly_steer_attempts returned UNKNOWN on absent V2
    attempts, wedging restore_active_polls, active_polls, and the durable Turn forever.
    Gap: Existing F3 steer tests only seeded attempts present in /message.
    """
    from storage import message_deliveries as delivery_store

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id = f"turn_unwritten_{mode}"
    oc_sid = f"oc_unw_{mode}"
    unwritten_steer_id = "atm_" + ("22334455" * 4)

    _seed_durable_turn_with_steer(
        session_turns,
        engine,
        session_id=session_id,
        turn_id=turn_id,
        oc_sid=oc_sid,
        init_delivery_id=f"del_init_unw_{mode}",
        steer_delivery_id=f"del_steer_unw_{mode}",
        steer_attempt_id=unwritten_steer_id,
        steer_text="never reached opencode",
    )

    rows_desc = (
        [
            {
                "id": "msg_unw_done",
                "type": "assistant",
                "finish": "stop",
                "time": {"created": 2001, "completed": 2002},
                "content": [{"type": "text", "text": "Offline reply"}],
            },
            {
                "id": ATTEMPT_MSG_ID,
                "type": "user",
                "time": {"created": 2000},
                "text": "initial task",
                "metadata": {"avibeAttempt": ATTEMPT_ID},
            },
        ]
        if mode == "completed"
        else [
            {
                "id": ATTEMPT_MSG_ID,
                "type": "user",
                "time": {"created": 2000},
                "text": "initial task",
                "metadata": {"avibeAttempt": ATTEMPT_ID},
            },
        ]
    )

    async def _run() -> None:
        routes = [
            ("GET", f"/api/session/{oc_sid}/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", f"/api/session/{oc_sid}/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id=oc_sid,
                base_session_id=session_id,
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
                logical_turn_id=turn_id,
            )
            h = _build_restore_harness({oc_sid: poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )
            if mode == "completed":
                async def _emit_and_complete(_ctx, txt, **kw):
                    h.results_emitted.append((txt, kw))
                    session_turns._terminalize_durable_turn(
                        turn_id,
                        "completed",
                        settled_by="terminal_result",
                        evidence_kind="terminal_result",
                        evidence={"test": True},
                    )

                h.agent.emit_result_message = _emit_and_complete  # type: ignore[method-assign]

            assert await h.agent.restore_active_polls() == 0
            assert h.removed == [oc_sid]
            assert oc_sid not in h.agent._polls_awaiting_restore
            if mode == "completed":
                assert [txt for txt, _ in h.results_emitted] == ["Offline reply"]
            else:
                assert len(h.failures_emitted) == 1

            with engine.connect() as conn:
                final_turn = delivery_store.get_turn(conn, turn_id)
                final_steer = delivery_store.get_delivery(conn, f"del_steer_unw_{mode}")
            assert final_turn is not None and final_turn["state"] == "terminal"
            assert final_steer is not None
            assert final_steer["state"] in {"queued", "claimed"}
            assert final_steer["state"] != "accepted"

    asyncio.run(_run())


def test_f1b_dead_v2_pending_inbox_steer_cancels_exact_id_only_and_requeues(
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: An unresolved steer pending in V2 /inbox on a dead generation + idle
    replacement is cancelled by its exact inboxID (DELETE /api/session/:sid/inbox/:id),
    preserving unrelated inbox items, verified unconsumed, and transitioned via
    NOT_ACTIVE -> queued without leaking into the next Turn.

    Regression: Pending dead-turn inbox steers were left stranded in OpenCode's
    session_inbox and merged into the next unrelated Turn's model prompt.
    Gap: No test verified exact-ID inbox deletion and preservation of unrelated items.
    """
    from storage import message_deliveries as delivery_store

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id = "turn_inbox_cancel_1"
    steer_attempt_id = "atm_" + ("44556677" * 4)
    steer_inbox_id = "msg_" + ("44556677" * 4)

    _seed_durable_turn_with_steer(
        session_turns,
        engine,
        session_id=session_id,
        turn_id=turn_id,
        oc_sid="oc_ic_1",
        init_delivery_id="del_init_ic_1",
        steer_delivery_id="del_steer_ic_1",
        steer_attempt_id=steer_attempt_id,
        steer_text="pending inbox steer",
    )

    inbox_state = [
        {"id": steer_inbox_id, "payload": {"metadata": {"avibeAttempt": steer_attempt_id}}},
        {"id": "msg_unrelated_other", "payload": {"metadata": {"avibeAttempt": "atm_unrelated"}}},
    ]
    deleted_ids: list[str] = []
    rows_desc = [
        {
            "id": ATTEMPT_MSG_ID,
            "type": "user",
            "time": {"created": 2000},
            "text": "initial task",
            "metadata": {"avibeAttempt": ATTEMPT_ID},
        },
    ]

    async def _delete_inbox(request: web.Request) -> web.Response:
        iid = request.match_info["inbox_id"]
        deleted_ids.append(iid)
        inbox_state[:] = [item for item in inbox_state if item.get("id") != iid]
        return web.Response(status=204)

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_ic_1/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_ic_1/inbox", lambda _r: web.json_response({"data": list(inbox_state)})),
            ("DELETE", "/api/session/oc_ic_1/inbox/{inbox_id}", _delete_inbox),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id="oc_ic_1",
                base_session_id=session_id,
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
                logical_turn_id=turn_id,
            )
            h = _build_restore_harness({"oc_ic_1": poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )

            assert await h.agent.restore_active_polls() == 0
            assert deleted_ids == [steer_inbox_id]
            assert [item["id"] for item in inbox_state] == ["msg_unrelated_other"]
            assert h.removed == ["oc_ic_1"]
            assert len(h.failures_emitted) == 1

            with engine.connect() as conn:
                final_turn = delivery_store.get_turn(conn, turn_id)
                final_steer = delivery_store.get_delivery(conn, "del_steer_ic_1")
            assert final_turn is not None and final_turn["state"] == "terminal"
            assert final_steer is not None and final_steer["state"] in {"queued", "claimed"}

    asyncio.run(_run())


def test_f1bc_already_accepted_inbox_steer_cancels_exact_id_and_blocks_false_completed(
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: When a steer belonging specifically to logical_turn_id was already
    materialized as state='accepted' before restart (not in unresolved_deliveries)
    yet remains unconsumed in V2 /inbox alongside a pre-steer completed assistant
    message, restore cancels that exact inboxID (preserving unrelated inbox items),
    does not replay/re-queue it, and settles the Turn as interrupted rather than
    falsely completing with the pre-steer reply.

    Regression: Already-accepted steers were invisible to unresolved_deliveries, so
    they leaked into Turn 2 and allowed Turn 1 to falsely settle as completed.
    Gap: Existing tests only covered unresolved steering deliveries.
    """
    from storage import message_deliveries as delivery_store

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id = "turn_acc_inbox_1"
    steer_attempt_id = "atm_" + ("66778899" * 4)
    steer_inbox_id = "msg_" + ("66778899" * 4)

    _seed_durable_turn_with_steer(
        session_turns,
        engine,
        session_id=session_id,
        turn_id=turn_id,
        oc_sid="oc_ai_1",
        init_delivery_id="del_init_ai_1",
        steer_delivery_id="del_steer_ai_1",
        steer_attempt_id=steer_attempt_id,
        steer_text="already accepted steer",
        materialize_accepted=True,
    )

    inbox_state = [
        {"id": steer_inbox_id, "payload": {"metadata": {"avibeAttempt": steer_attempt_id}}},
        {"id": "msg_other_turn_keep", "payload": {"metadata": {"avibeAttempt": "atm_other_turn"}}},
    ]
    deleted_ids: list[str] = []
    rows_desc = [
        {
            "id": "msg_pre_steer_done",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 2001, "completed": 2002},
            "content": [{"type": "text", "text": "Pre-steer reply"}],
        },
        {
            "id": ATTEMPT_MSG_ID,
            "type": "user",
            "time": {"created": 2000},
            "text": "initial task",
            "metadata": {"avibeAttempt": ATTEMPT_ID},
        },
    ]

    async def _delete_inbox(request: web.Request) -> web.Response:
        iid = request.match_info["inbox_id"]
        deleted_ids.append(iid)
        inbox_state[:] = [item for item in inbox_state if item.get("id") != iid]
        return web.Response(status=204)

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_ai_1/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_ai_1/inbox", lambda _r: web.json_response({"data": list(inbox_state)})),
            ("DELETE", "/api/session/oc_ai_1/inbox/{inbox_id}", _delete_inbox),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id="oc_ai_1",
                base_session_id=session_id,
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
                logical_turn_id=turn_id,
            )
            h = _build_restore_harness({"oc_ai_1": poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )

            assert await h.agent.restore_active_polls() == 0
            assert deleted_ids == [steer_inbox_id]
            assert [item["id"] for item in inbox_state] == ["msg_other_turn_keep"]
            assert h.results_emitted == []
            assert len(h.failures_emitted) == 1
            assert h.removed == ["oc_ai_1"]

            with engine.connect() as conn:
                final_turn = delivery_store.get_turn(conn, turn_id)
                final_steer = delivery_store.get_delivery(conn, "del_steer_ai_1")
            assert final_turn is not None and final_turn["state"] == "terminal"
            assert final_turn["terminal_outcome"] == "failed"
            assert final_steer is not None and final_steer["state"] == "accepted"

    asyncio.run(_run())


@pytest.mark.parametrize(
    "failure_mode",
    ["http_500", "malformed_json", "malformed_messages", "busy_recheck", "v1_refresh_error"],
)
def test_f1_unknown_malformed_busy_race_and_v1_preserve_safety_without_blind_replay(
    failure_mode: str,
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: On HTTP errors, malformed V2 /inbox payloads, a replacement that
    becomes busy before in-lock settlement, or V1 protocol, restore never treats
    missing evidence as negative proof (no NOT_ACTIVE blind replay) and preserves
    the poll for retry.

    Regression: Conflating inbox errors/malformed responses or V1 absence with
    complete negative evidence would cause blind replay of already-sent steers.
    Gap: Error, malformed, busy-race, and V1 negative-evidence paths were untested.
    """
    from storage import message_deliveries as delivery_store

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id = f"turn_safe_{failure_mode}"
    oc_sid = f"oc_safe_{failure_mode}"
    steer_attempt_id = "atm_" + ("aa11bb22" * 4)

    _seed_durable_turn_with_steer(
        session_turns,
        engine,
        session_id=session_id,
        turn_id=turn_id,
        oc_sid=oc_sid,
        init_delivery_id=f"del_init_safe_{failure_mode}",
        steer_delivery_id=f"del_steer_safe_{failure_mode}",
        steer_attempt_id=steer_attempt_id,
        steer_text="uncertain steer",
    )

    rows_desc = [
        {
            "id": ATTEMPT_MSG_ID,
            "type": "user",
            "time": {"created": 2000},
            "text": "initial task",
            "metadata": {"avibeAttempt": ATTEMPT_ID},
        },
    ]

    async def _run() -> None:
        active_calls = 0
        message_calls = 0

        async def _message_handler(_req: web.Request) -> web.Response:
            nonlocal message_calls
            message_calls += 1
            if failure_mode == "malformed_messages" and message_calls >= 2:
                return web.json_response({"data": "not-a-list"})
            if failure_mode == "v1_refresh_error" and message_calls >= 2:
                return web.Response(status=500, text="v1 refresh failed")
            return web.json_response({"data": rows_desc, "cursor": {}})

        async def _active_handler(_req: web.Request) -> web.Response:
            nonlocal active_calls
            active_calls += 1
            if failure_mode == "busy_recheck" and active_calls >= 2:
                return web.json_response({"data": {oc_sid: {"type": "busy"}}})
            return web.json_response({"data": {}})

        async def _inbox_handler(_req: web.Request) -> web.Response:
            if failure_mode == "http_500":
                return web.Response(status=500, text="boom")
            if failure_mode == "malformed_json":
                return web.json_response({"data": "not-a-list"})
            return web.json_response({"data": []})

        routes = [
            ("GET", f"/api/session/{oc_sid}/message", _message_handler),
            ("GET", "/api/session/active", _active_handler),
            ("GET", f"/api/session/{oc_sid}/inbox", _inbox_handler),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            if failure_mode == "v1_refresh_error":
                client.protocol = PROTOCOL_V1
            poll = _make_poll(
                opencode_session_id=oc_sid,
                base_session_id=session_id,
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
                logical_turn_id=turn_id,
            )
            h = _build_restore_harness({oc_sid: poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )

            assert await h.agent.restore_active_polls() == 0
            assert h.removed == []
            assert oc_sid in h.agent._polls_awaiting_restore

            with engine.connect() as conn:
                final_steer = delivery_store.get_delivery(conn, f"del_steer_safe_{failure_mode}")
            assert final_steer is not None
            assert final_steer["state"] in {"steering", "reconciling_steer"}

    asyncio.run(_run())


def test_f1_accepted_inbox_steer_deleted_then_retry_still_blocks_false_completed(
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: When an already-accepted steer is deleted from V2 /inbox on pass 1
    and a transient /message read failure defers settlement, pass 2 (now seeing an
    empty /inbox alongside a pre-steer completed assistant reply) must still treat
    the accepted steer absent from /message as unanswered and settle as interrupted.

    Regression: Pass 2 skipped accepted steers absent from /inbox and falsely
    settled the Turn as completed with the pre-steer reply.
    Gap: Existing accepted-steer test only verified single-pass happy path.
    """
    from storage import message_deliveries as delivery_store

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id = "turn_acc_retry_1"
    steer_attempt_id = "atm_" + ("99887766" * 4)
    steer_inbox_id = "msg_" + ("99887766" * 4)

    _seed_durable_turn_with_steer(
        session_turns,
        engine,
        session_id=session_id,
        turn_id=turn_id,
        oc_sid="oc_ar_1",
        init_delivery_id="del_init_ar_1",
        steer_delivery_id="del_steer_ar_1",
        steer_attempt_id=steer_attempt_id,
        steer_text="accepted steer",
        materialize_accepted=True,
    )

    rows_desc = [
        {
            "id": "msg_asst_pre_steer",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 2001, "completed": 2002},
            "parts": [{"id": "prt_a1", "type": "text", "text": "PRE_STEER_REPLY"}],
        },
        {
            "id": ATTEMPT_MSG_ID,
            "type": "user",
            "time": {"created": 2000},
            "text": "initial task",
            "metadata": {"avibeAttempt": ATTEMPT_ID},
        },
    ]
    inbox_state = [
        {
            "id": steer_inbox_id,
            "payload": {"metadata": {"avibeAttempt": steer_attempt_id}},
        }
    ]
    fail_next_message_read = False

    async def _message_handler(_req: web.Request) -> web.Response:
        nonlocal fail_next_message_read
        # Fail the post-DELETE verification read on pass 1 so pass 2 retries with empty inbox.
        if fail_next_message_read:
            fail_next_message_read = False
            return web.Response(status=500, text="transient history read failure")
        return web.json_response({"data": rows_desc, "cursor": {}})

    async def _delete_inbox(request: web.Request) -> web.Response:
        nonlocal fail_next_message_read
        iid = request.match_info["inbox_id"]
        inbox_state[:] = [item for item in inbox_state if item.get("id") != iid]
        fail_next_message_read = True
        return web.Response(status=204)

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_ar_1/message", _message_handler),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_ar_1/inbox", lambda _r: web.json_response({"data": list(inbox_state)})),
            ("DELETE", "/api/session/oc_ar_1/inbox/{inbox_id}", _delete_inbox),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id="oc_ar_1",
                base_session_id=session_id,
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
                logical_turn_id=turn_id,
            )
            h = _build_restore_harness({"oc_ar_1": poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )

            # Pass 1 deletes inbox item then hits transient /message failure -> deferred.
            assert await h.agent.restore_active_polls() == 0
            assert inbox_state == []
            assert h.removed == []
            assert h.results_emitted == []
            assert "oc_ar_1" in h.agent._polls_awaiting_restore

            # Pass 2 sees empty inbox and pre-steer reply -> must still settle interrupted.
            assert await h.agent.restore_active_polls() == 0
            assert h.removed == ["oc_ar_1"]
            assert h.results_emitted == []
            assert len(h.failures_emitted) == 1

            with engine.connect() as conn:
                final_turn = delivery_store.get_turn(conn, turn_id)
                final_steer = delivery_store.get_delivery(conn, "del_steer_ar_1")
            assert final_turn is not None and final_turn["state"] == "terminal"
            assert final_steer is not None and final_steer["state"] == "accepted"

    asyncio.run(_run())


def test_f1_consume_during_cancel_defers_stale_snapshot_and_reclassifies_on_retry(
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: When an unresolved inbox steer is consumed into /message between
    the initial history read (containing a pre-steer completed assistant reply) and
    DELETE /inbox, restore records ACCEPTED (no replay) and defers settlement instead
    of settling as completed from the stale snapshot; the next pass reclassifies from
    fresh history.

    Regression: Returning ACCEPTED without deferring allowed the stale pre-steer
    assistant reply to complete the Turn while the newly consumed steer was unanswered.
    Gap: No existing test exercised consumption racing cancellation alongside a
    pre-steer completed assistant message.
    """
    from storage import message_deliveries as delivery_store

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id = "turn_race_consume_1"
    steer_attempt_id = "atm_" + ("11223344" * 4)
    steer_inbox_id = "msg_" + ("11223344" * 4)

    _seed_durable_turn_with_steer(
        session_turns,
        engine,
        session_id=session_id,
        turn_id=turn_id,
        oc_sid="oc_rc_1",
        init_delivery_id="del_init_rc_1",
        steer_delivery_id="del_steer_rc_1",
        steer_attempt_id=steer_attempt_id,
        steer_text="racing steer",
    )

    rows_desc: list[dict[str, Any]] = [
        {
            "id": "msg_asst_pre_steer",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 2001, "completed": 2002},
            "parts": [{"id": "prt_a1", "type": "text", "text": "PRE_STEER_REPLY"}],
        },
        {
            "id": ATTEMPT_MSG_ID,
            "type": "user",
            "time": {"created": 2000},
            "text": "initial task",
            "metadata": {"avibeAttempt": ATTEMPT_ID},
        },
    ]
    inbox_state = [
        {
            "id": steer_inbox_id,
            "payload": {"metadata": {"avibeAttempt": steer_attempt_id}},
        }
    ]

    async def _delete_inbox(request: web.Request) -> web.Response:
        # Simulate consumption winning the race before DELETE executes.
        iid = request.match_info["inbox_id"]
        inbox_state[:] = [item for item in inbox_state if item.get("id") != iid]
        rows_desc.insert(
            0,
            {
                "id": steer_inbox_id,
                "type": "user",
                "time": {"created": 2005},
                "text": "racing steer",
                "metadata": {"avibeAttempt": steer_attempt_id},
            },
        )
        return web.Response(status=404)

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_rc_1/message", lambda _r: web.json_response({"data": list(rows_desc), "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_rc_1/inbox", lambda _r: web.json_response({"data": list(inbox_state)})),
            ("DELETE", "/api/session/oc_rc_1/inbox/{inbox_id}", _delete_inbox),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id="oc_rc_1",
                base_session_id=session_id,
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
                logical_turn_id=turn_id,
            )
            h = _build_restore_harness({"oc_rc_1": poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )

            # Pass 1 records ACCEPTED but defers settlement instead of emitting PRE_STEER_REPLY.
            assert await h.agent.restore_active_polls() == 0
            assert h.results_emitted == []
            assert h.removed == []
            assert "oc_rc_1" in h.agent._polls_awaiting_restore
            with engine.connect() as conn:
                mid_steer = delivery_store.get_delivery(conn, "del_steer_rc_1")
            assert mid_steer is not None and mid_steer["state"] == "accepted"

            # Pass 2 re-reads fresh history where the consumed steer has no reply -> interrupted.
            assert await h.agent.restore_active_polls() == 0
            assert h.removed == ["oc_rc_1"]
            assert h.results_emitted == []
            assert len(h.failures_emitted) == 1

    asyncio.run(_run())


def test_f1_consume_before_inbox_read_marks_accepted_and_defers_without_replay(
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: When an unresolved steer is consumed from V2 /inbox into /message
    after the initial /message snapshot but before the first /inbox read, restore
    must read /message AFTER /inbox before declaring NOT_ACTIVE, record ACCEPTED
    (never requeue/replay), and defer stale pre-steer completion so pass 2 reclassifies
    from fresh history.

    Regression: Seeing an empty /inbox against a stale pre-inbox /message snapshot
    returned NOT_ACTIVE, requeuing an already-consumed steer and completing the Turn
    with the stale pre-steer assistant reply.
    Gap: Existing consume-during-cancel test only exercised consumption after /inbox
    returned a pending item.
    """
    from storage import message_deliveries as delivery_store

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id = "turn_race_before_inbox_1"
    steer_attempt_id = "atm_" + ("55667788" * 4)
    steer_msg_id = "msg_" + ("55667788" * 4)

    _seed_durable_turn_with_steer(
        session_turns,
        engine,
        session_id=session_id,
        turn_id=turn_id,
        oc_sid="oc_rbi_1",
        init_delivery_id="del_init_rbi_1",
        steer_delivery_id="del_steer_rbi_1",
        steer_attempt_id=steer_attempt_id,
        steer_text="consumed before inbox read",
    )

    rows_desc: list[dict[str, Any]] = [
        {
            "id": "msg_asst_pre_steer",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 2001, "completed": 2002},
            "parts": [{"id": "prt_a1", "type": "text", "text": "PRE_STEER_REPLY"}],
        },
        {
            "id": ATTEMPT_MSG_ID,
            "type": "user",
            "time": {"created": 2000},
            "text": "initial task",
            "metadata": {"avibeAttempt": ATTEMPT_ID},
        },
    ]
    consumed_injected = False

    async def _inbox_handler(_req: web.Request) -> web.Response:
        nonlocal consumed_injected
        # Simulate consumption completing after initial /message snapshot and before /inbox read.
        if not consumed_injected:
            consumed_injected = True
            rows_desc.insert(
                0,
                {
                    "id": steer_msg_id,
                    "type": "user",
                    "time": {"created": 2005},
                    "text": "consumed before inbox read",
                    "metadata": {"avibeAttempt": steer_attempt_id},
                },
            )
        return web.json_response({"data": []})

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_rbi_1/message", lambda _r: web.json_response({"data": list(rows_desc), "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_rbi_1/inbox", _inbox_handler),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id="oc_rbi_1",
                base_session_id=session_id,
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
                logical_turn_id=turn_id,
            )
            h = _build_restore_harness({"oc_rbi_1": poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )

            # Pass 1 discovers consumption via post-inbox /message refresh -> ACCEPTED, deferred, no replay.
            assert await h.agent.restore_active_polls() == 0
            assert h.results_emitted == []
            assert h.removed == []
            assert "oc_rbi_1" in h.agent._polls_awaiting_restore
            with engine.connect() as conn:
                mid_steer = delivery_store.get_delivery(conn, "del_steer_rbi_1")
            assert mid_steer is not None and mid_steer["state"] == "accepted"

            # Pass 2 reclassifies from fresh history where consumed steer has no reply -> interrupted.
            assert await h.agent.restore_active_polls() == 0
            assert h.removed == ["oc_rbi_1"]
            assert h.results_emitted == []
            assert len(h.failures_emitted) == 1

    asyncio.run(_run())


def test_r3_accepted_inbox_steer_records_crash_safe_disposition_and_explicit_notice(
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: Before DELETE /inbox/:id on an already-accepted steer, restore persists
    an idempotent steer_inbox_cancellation (disposition='pending_delete', message_id,
    no duplicate text) in delivery_history_json; across a post-DELETE failure/retry,
    pass 2 finalizes disposition='undelivered_cancelled', emits the explicit localized
    opencodeCancelledPendingSteer notice (not generic opencodeEmptyResponse), and
    never replays the steer.

    Regression: Deleting the inbox item left the delivery silently 'accepted' with no
    cancellation record after a crash and surfaced only a generic empty-response error.
    Gap: Prior accepted-steer retry test did not assert durable pre-DELETE intent,
    finalized disposition, or user-visible cancellation notice.
    """
    import json
    from storage import message_deliveries as delivery_store

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id = "turn_r3_cancel_disp_1"
    steer_attempt_id = "atm_" + ("778899aa" * 4)
    steer_inbox_id = "msg_" + ("778899aa" * 4)

    _seed_durable_turn_with_steer(
        session_turns,
        engine,
        session_id=session_id,
        turn_id=turn_id,
        oc_sid="oc_r3_cd_1",
        init_delivery_id="del_init_r3_cd_1",
        steer_delivery_id="del_steer_r3_cd_1",
        steer_attempt_id=steer_attempt_id,
        steer_text="important follow-up instruction",
        materialize_accepted=True,
    )

    rows_desc = [
        {
            "id": "msg_asst_pre_steer",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 2001, "completed": 2002},
            "parts": [{"id": "prt_a1", "type": "text", "text": "PRE_STEER_REPLY"}],
        },
        {
            "id": ATTEMPT_MSG_ID,
            "type": "user",
            "time": {"created": 2000},
            "text": "initial task",
            "metadata": {"avibeAttempt": ATTEMPT_ID},
        },
    ]
    inbox_state = [
        {"id": steer_inbox_id, "payload": {"metadata": {"avibeAttempt": steer_attempt_id}}}
    ]
    pre_delete_dispositions: list[str] = []
    fail_next_message_read = False

    async def _message_handler(_req: web.Request) -> web.Response:
        nonlocal fail_next_message_read
        if fail_next_message_read:
            fail_next_message_read = False
            return web.Response(status=500, text="crash after delete")
        return web.json_response({"data": rows_desc, "cursor": {}})

    async def _delete_inbox(request: web.Request) -> web.Response:
        nonlocal fail_next_message_read
        with engine.connect() as conn:
            row = delivery_store.get_delivery(conn, "del_steer_r3_cd_1")
        events = json.loads(row["delivery_history_json"])["events"] if row else []
        pre_delete_dispositions.extend(
            str(ev.get("disposition"))
            for ev in events
            if ev.get("kind") == "steer_inbox_cancellation"
        )
        iid = request.match_info["inbox_id"]
        inbox_state[:] = [item for item in inbox_state if item.get("id") != iid]
        fail_next_message_read = True
        return web.Response(status=204)

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_r3_cd_1/message", _message_handler),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_r3_cd_1/inbox", lambda _r: web.json_response({"data": list(inbox_state)})),
            ("DELETE", "/api/session/oc_r3_cd_1/inbox/{inbox_id}", _delete_inbox),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id="oc_r3_cd_1",
                base_session_id=session_id,
                generation_id="ocg_dead_original",
                attempt_id=ATTEMPT_ID,
                logical_turn_id=turn_id,
            )
            h = _build_restore_harness({"oc_r3_cd_1": poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )

            # Pass 1 records pending_delete BEFORE DELETE, then hits failure -> deferred.
            assert await h.agent.restore_active_polls() == 0
            assert pre_delete_dispositions == ["pending_delete"]
            assert h.removed == []

            # Pass 2 finalizes undelivered_cancelled and emits explicit cancellation notice.
            assert await h.agent.restore_active_polls() == 0
            assert h.removed == ["oc_r3_cd_1"]
            assert h.results_emitted == []
            assert len(h.failures_emitted) == 1
            failure_args = h.failures_emitted[0]
            assert "not delivered" in str(failure_args)
            assert "send it again" in str(failure_args)

            with engine.connect() as conn:
                final_steer = delivery_store.get_delivery(conn, "del_steer_r3_cd_1")
            assert final_steer is not None and final_steer["state"] == "accepted"
            cancel_events = [
                ev
                for ev in json.loads(final_steer["delivery_history_json"])["events"]
                if ev.get("kind") == "steer_inbox_cancellation"
            ]
            assert [ev["disposition"] for ev in cancel_events] == [
                "pending_delete",
                "undelivered_cancelled",
            ]
            assert cancel_events[-1]["message_id"] == final_steer["message_id"]
            assert "recoverable_text" not in cancel_events[-1]

    asyncio.run(_run())


@pytest.mark.parametrize(
    "case",
    ["accepted_unpublished", "failed_baseline", "old_empty_baseline", "accepted_v1_steer", "unresolved_v1_steer", "unknown_writer_no_start_proof"],
)
def test_r3_v1_written_turn_restored_on_v2_replacement_preserves_reply_and_avoids_replay(
    case: str,
    tmp_path,
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A migrated start and each follow-up require their own identity, even without a writer marker."""
    from storage import message_deliveries as delivery_store

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id = f"turn_r3_v1_on_v2_{case}"
    oc_sid = f"oc_r3_v1_{case}"
    steer_attempt_id = "atm_" + ("ccddeeff" * 4)

    _seed_durable_turn_with_steer(
        session_turns,
        engine,
        session_id=session_id,
        turn_id=turn_id,
        oc_sid=oc_sid,
        init_delivery_id=f"del_init_r3_{case}",
        steer_delivery_id=f"del_steer_r3_{case}",
        steer_attempt_id=steer_attempt_id,
        steer_text=(
            "unmatched steer never written"
            if case == "unknown_writer_no_start_proof"
            else "v1 steer already consumed"
        ),
        materialize_accepted=case in {"accepted_v1_steer", "accepted_unpublished"},
    )

    if case != "unknown_writer_no_start_proof":
        mapping = {ATTEMPT_ID: "msg_v1_init_user"}
        if case != "accepted_unpublished":
            mapping[steer_attempt_id] = "msg_v1_steer_user"
        _legacy_attempts(monkeypatch, tmp_path, oc_sid, mapping)

    # V1 history migrated to V2 has no V2 metadata.avibeAttempt on the user messages.
    rows_desc = [
        {
            "id": "msg_v1_final_reply",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 2005, "completed": 2006},
            "content": [{"type": "text", "text": "V1_COMPLETED_REPLY"}],
        },
        {
            "id": "msg_v1_steer_user",
            "type": "user",
            "time": {"created": 2002},
            "text": "v1 steer already consumed",
        },
        {
            "id": "msg_v1_init_user",
            "type": "user",
            "time": {"created": 2000},
            "text": "initial task",
        },
    ]

    # Older snapshots cannot distinguish an empty session from a failed baseline GET.
    if case in {"failed_baseline", "old_empty_baseline"}:
        rows_desc.extend([
            {"id": "prior_reply", "type": "assistant", "finish": "stop",
             "time": {"created": 1001, "completed": 1002}, "content": [{"type": "text", "text": "OLD"}]},
            {"id": "prior_user", "type": "user", "time": {"created": 1000}, "text": "initial task"},
        ])
    if case == "accepted_unpublished":
        rows_desc.pop(1)

    async def _run() -> None:
        routes = [
            ("GET", f"/api/session/{oc_sid}/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", f"/api/session/{oc_sid}/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_v2_replacement") as client:
            poll = _make_poll(
                opencode_session_id=oc_sid,
                base_session_id=session_id,
                generation_id="ocg_dead_v1_original",
                attempt_id=ATTEMPT_ID,
                logical_turn_id=turn_id,
            )
            if case != "unknown_writer_no_start_proof":
                poll.processing_indicator["opencode_protocol"] = PROTOCOL_V1
            if case == "failed_baseline":
                poll.processing_indicator["opencode_baseline_unavailable"] = True
            h = _build_restore_harness({oc_sid: poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )
            # Mark initial start already accepted (active turn) as in a mid-turn upgrade.
            assert await h.agent._reconcile_readonly_start_acceptance(
                poll,
                logical_turn_id=turn_id,
                start_attempt_id=ATTEMPT_ID,
                start_attempt_found=True,
            )
            if case != "unknown_writer_no_start_proof":
                async def _emit_and_complete(_ctx, txt, **kw):
                    h.results_emitted.append((txt, kw))
                    session_turns._terminalize_durable_turn(
                        turn_id,
                        "completed",
                        settled_by="terminal_result",
                        evidence_kind="terminal_result",
                        evidence={"test": True},
                    )

                h.agent.emit_result_message = _emit_and_complete  # type: ignore[method-assign]
            if case == "accepted_unpublished":
                # A lost cleanup write must not replay either visible output.
                remove = h.sessions.remove_active_poll
                def fail_delete(_sid):
                    raise OSError("cleanup busy")
                h.sessions.remove_active_poll = fail_delete
                async def deliver(_controller, _context, event):
                    h.outputs_emitted.append(event)
                    return SimpleNamespace(delivered=True)
                monkeypatch.setattr(agent_mod, "emit_output", deliver)
                assert await h.agent.restore_active_polls() == 0
                assert not h.removed and oc_sid in h.agent._polls_awaiting_restore
                h.sessions.remove_active_poll = remove
            assert await h.agent.restore_active_polls() == 0
            if case != "unknown_writer_no_start_proof":
                assert [txt for txt, _ in h.results_emitted] == ["V1_COMPLETED_REPLY"]
                assert h.failures_emitted == []
                assert h.removed == [oc_sid]
                with engine.connect() as conn:
                    steer_row = delivery_store.get_delivery(conn, f"del_steer_r3_{case}")
                assert steer_row is not None and steer_row["state"] == "accepted"
                assert "undelivered_cancelled" not in steer_row["delivery_history_json"]
                assert not _starts
                if case == "accepted_unpublished":
                    assert len(h.outputs_emitted) == 1
                    notice = h.outputs_emitted[0]
                    assert "follow-up" in notice.text and "couldn’t confirm" in notice.text
                    assert not notice.output.completes_turn
                    assert notice.output.idempotency_key == f"backend-failure:opencode-followup:{turn_id}"
                else:
                    assert not h.outputs_emitted
            else:
                assert h.removed == [oc_sid]
                assert len(h.failures_emitted) == 1
                assert not h.results_emitted
                with engine.connect() as conn:
                    row = delivery_store.get_delivery(conn, f"del_steer_r3_{case}")
                assert row["state"] == "retired" and "unknown" in row["delivery_history_json"]

    asyncio.run(_run())


def test_r3_v2_client_rejects_inconclusive_status_inbox_and_message_reads() -> None:
    """Contract: OpenCodeV2ServerClient requires HTTP 200, valid item IDs, strict
    pagination termination, and a validated /api/session/active dict on recovery
    read paths (inbox, find_pending_attempt, messages, status), raising RuntimeError
    on 202/204/404/malformed/repeated-cursor responses instead of returning empty/idle.

    Regression: 202/204/404/missing-id/repeated-cursor/malformed-active responses
    passed as negative proof or idle, enabling start/steer replay or premature settle.
    Gap: Existing client tests did not cover 202/204/404, missing IDs, repeated/bad
    cursors, or malformed /api/session/active responses.
    """
    from modules.agents.opencode.v2_client import OpenCodeV2ServerClient

    async def _run() -> None:
        status_to_send = 200
        body_to_send: Any = {"data": []}
        raw_empty = False

        async def _handler(_req: web.Request) -> web.Response:
            if raw_empty:
                return web.Response(status=status_to_send, text="")
            return web.json_response(body_to_send, status=status_to_send)

        app = web.Application()
        app.router.add_get("/{tail:.*}", _handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        client = OpenCodeV2ServerClient(f"http://127.0.0.1:{port}", auth_secret="test-secret")
        try:
            bad_cases = [
                (client.list_pending_inbox_items, ("sid", "/tmp"), 202, {"data": []}, False),
                (client.list_pending_inbox_items, ("sid", "/tmp"), 204, None, True),
                (client.list_pending_inbox_items, ("sid", "/tmp"), 404, {"error": "nf"}, False),
                (client.list_pending_inbox_items, ("sid", "/tmp"), 200, {"data": [{}]}, False),
                (client.find_pending_attempt, ("sid", "/tmp", ATTEMPT_ID), 204, None, True),
                (client.find_pending_attempt, ("sid", "/tmp", ATTEMPT_ID), 404, {"error": "nf"}, False),
                (client.list_messages, ("sid", "/tmp"), 202, {"data": []}, False),
                (client.list_messages, ("sid", "/tmp"), 204, None, True),
                (client.list_messages, ("sid", "/tmp"), 200, {"data": [{"type": "user"}]}, False),
                (client.list_messages, ("sid", "/tmp"), 200, {"data": [], "cursor": "bad"}, False),
                (client.list_messages, ("sid", "/tmp"), 200, {"data": [], "cursor": {"next": 3}}, False),
                (client.list_messages, ("sid", "/tmp"), 200, {"data": [], "cursor": {"next": "again"}}, False),
                (client.get_session_status, ("sid", "/tmp"), 202, {"data": {}}, False),
                (client.get_session_status, ("sid", "/tmp"), 200, {}, False),
                (client.get_session_status, ("sid", "/tmp"), 200, {"data": []}, False),
                (client.get_session_status, ("sid", "/tmp"), 200, {"data": {"sid": "bad"}}, False),
                (client.get_session_status, ("sid", "/tmp"), 200, {"data": {"sid": {"type": "other"}}}, False),
                (client.get_session_status, ("sid", "/tmp"), 200, {"data": {"other_sid": "bad"}}, False),
                (client.get_session_status, ("sid", "/tmp"), 200, {"data": {"other_sid": {"type": "weird"}}}, False),
            ]
            for fn, args, st, payload, is_empty in bad_cases:
                status_to_send = st
                body_to_send = payload
                raw_empty = is_empty
                with pytest.raises(RuntimeError):
                    await fn(*args)

            # Valid idle and running responses still work normally.
            raw_empty = False
            status_to_send = 200
            body_to_send = {"data": {}}
            assert await client.get_session_status("sid", "/tmp") is None
            body_to_send = {"data": {"sid": {"type": "running"}}}
            assert await client.get_session_status("sid", "/tmp") == {"type": "busy"}
        finally:
            await client.close_http_session()
            await runner.cleanup()

    asyncio.run(_run())


def test_r3_inbox_id_validation_rejects_missing_and_unsafe_path_segments() -> None:
    """Contract: match_pending_inbox_item_id never fabricates expected_id when an item
    matched by metadata lacks a valid id, and cancel_pending_inbox_item rejects missing
    or unsafe path-segment IDs before issuing DELETE.

    Regression: Missing IDs fell back to expected_id and unsafe IDs were interpolated
    raw into DELETE /api/session/:sid/inbox/:id.
    Gap: No test covered missing/unsafe inbox_id validation.
    """
    from modules.agents.opencode.v2_client import (
        OpenCodeV2ServerClient,
        V2_ATTEMPT_METADATA_KEY,
        match_pending_inbox_item_id,
    )

    aid = "atm_" + ("22" * 16)
    with pytest.raises(ValueError):
        match_pending_inbox_item_id([{"payload": {"metadata": {V2_ATTEMPT_METADATA_KEY: aid}}}], aid)
    with pytest.raises(ValueError):
        match_pending_inbox_item_id(
            [{"id": "bad/seg", "payload": {"metadata": {V2_ATTEMPT_METADATA_KEY: aid}}}],
            aid,
        )

    async def _run() -> None:
        client = OpenCodeV2ServerClient("http://127.0.0.1:1", auth_secret="test-secret")
        called: list[str] = []

        async def _capture(method: str, path: str, **_kw: Any) -> tuple[int, None]:
            called.append(f"{method} {path}")
            return 204, None

        client._request_json = _capture  # type: ignore[method-assign]
        try:
            for bad_id in ["", " ", ".", "..", "a/b", "a\\b", "a?slot=1", "a#frag", "a%2fb"]:
                with pytest.raises(ValueError):
                    await client.cancel_pending_inbox_item("sid", "/tmp", bad_id)
            assert called == []
            assert await client.cancel_pending_inbox_item("sid", "/tmp", "msg_valid_123") is True
            assert called == ["DELETE /api/session/sid/inbox/msg_valid_123"]
        finally:
            await client.close_http_session()

    asyncio.run(_run())


def test_r3_5452_item4_prompt_async_ignores_malformed_2xx_body_without_replay() -> None:
    """Contract: OpenCodeV2ServerClient.prompt_async treats any 2xx response as
    accepted without parsing the body as JSON, so a malformed/non-JSON 2xx steer
    reply never raises or triggers steer requeue/duplication.

    Regression: _request_json parsed non-empty 2xx bodies as JSON, raising on
    malformed 2xx prompt_async replies and causing steer replay.
    Gap: No existing test sent a malformed non-JSON 2xx body to prompt_async.
    """
    from modules.agents.opencode.v2_client import OpenCodeV2ServerClient

    async def _run() -> None:
        app = web.Application()
        app.router.add_post(
            "/api/session/ses_1/prompt",
            lambda _req: web.Response(
                status=202,
                body=b"\xff\xfeaccepted-non-utf8",
                content_type="application/octet-stream",
            ),
        )
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        client = OpenCodeV2ServerClient(f"http://127.0.0.1:{port}", auth_secret="test-secret")
        client.ensure_plugin_ready = AsyncMock()
        try:
            result = await client.prompt_async(
                "ses_1",
                "/tmp",
                "steer text",
                attempt_id=ATTEMPT_ID,
                is_steer=True,
            )
            assert result is None
        finally:
            await client.close_http_session()
            await runner.cleanup()

    asyncio.run(_run())


def test_r3_5484_item1_missing_start_keeps_poll_on_refusal_and_never_classifies_v1_user_only_missing(
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: (1) When reconcile_start_attempt_not_written refuses (returns False)
    on a non-terminal Turn, _retire_missing_restored_poll preserves the poll instead
    of deleting it and stranding the Session. (2) A V1-written user-only turn restored
    on a V2 replacement (where start_attempt_id is invisible to V2) is never classed
    as missing_start and never replays the start.

    Regression: _retire_missing_restored_poll ignored False returns and deleted polls,
    and V1 user-only turns on V2 were misclassified as missing_start.
    Gap: Neither refusal preservation nor V1 user-only on V2 was covered.
    """
    from storage import message_deliveries as delivery_store

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"

    # Case 1: accepted turn refuses not_written -> poll MUST be preserved.
    turn_id_1 = "turn_r3_5484_refuse"
    _seed_durable_turn_with_steer(
        session_turns,
        engine,
        session_id=session_id,
        turn_id=turn_id_1,
        oc_sid="oc_5484_1",
        init_delivery_id="del_init_5484_1",
        steer_delivery_id="del_steer_5484_1",
        steer_attempt_id="atm_" + ("12345678" * 4),
        steer_text="unused",
    )

    async def _run() -> None:
        routes_empty = [
            ("GET", "/api/session/oc_5484_1/message", lambda _r: web.json_response({"data": [], "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_5484_1/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes_empty, generation_id="ocg_v2_rep") as client:
            poll = _make_poll(
                opencode_session_id="oc_5484_1",
                base_session_id=session_id,
                generation_id="ocg_dead_orig",
                attempt_id=ATTEMPT_ID,
                logical_turn_id=turn_id_1,
            )
            poll.processing_indicator["opencode_protocol"] = PROTOCOL_V2
            h = _build_restore_harness({"oc_5484_1": poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )
            with engine.connect() as conn:
                turn_row = delivery_store.get_turn(conn, turn_id_1)
            real_start_attempt_id = str((turn_row or {}).get("start_attempt_id") or ATTEMPT_ID)
            poll.processing_indicator["delivery_start_attempt_id"] = real_start_attempt_id
            # Materialize start acceptance so reconcile_start_attempt_not_written refuses (returns False).
            assert await h.agent._reconcile_readonly_start_acceptance(
                poll,
                logical_turn_id=turn_id_1,
                start_attempt_id=real_start_attempt_id,
                start_attempt_found=True,
            )
            assert await h.agent.restore_active_polls() == 0
            assert h.removed == []
            assert "oc_5484_1" in h.agent._polls_awaiting_restore

        # Terminalize Turn 1 so Case 2 can seed a fresh Turn on the same test session.
        session_turns._terminalize_durable_turn(
            turn_id_1,
            "completed",
            settled_by="terminal_result",
            evidence_kind="terminal_result",
            evidence={"test": True},
        )

        # Case 2: V1-written user-only turn on V2 replacement is NOT classed as missing_start.
        turn_id_2 = "turn_r3_5484_v1_user_only"
        with engine.begin() as conn:
            init_del = delivery_store.insert_delivery(
                conn,
                delivery_id="del_init_5484_2",
                session_id=session_id,
                priority="p3",
                state="queued",
                snapshot=delivery_store.message_snapshot(
                    scope_id=None,
                    session_id=session_id,
                    platform="avibe",
                    author="user",
                    source="human",
                    text="v1 user only",
                ),
                dispatch_text="v1 user only",
            )
            assert session_turns._claim_start_batch(
                conn,
                owner=SimpleNamespace(
                    session_id=session_id,
                    backend="opencode",
                    session_anchor=session_id,
                    workdir="/tmp/work",
                    admitted=True,
                    identity=None,
                ),
                turn_id=turn_id_2,
                session_id=session_id,
                backend="opencode",
                deliveries=[init_del],
                dispatch_text="v1 user only",
            ) is not None

        v1_user_only_rows = [
            {"id": "msg_v1_only_user", "type": "user", "time": {"created": 2000}, "text": "v1 user only"}
        ]
        routes_v1 = [
            ("GET", "/api/session/oc_5484_2/message", lambda _r: web.json_response({"data": v1_user_only_rows, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_5484_2/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes_v1, generation_id="ocg_v2_rep2") as client2:
            poll2 = _make_poll(
                opencode_session_id="oc_5484_2",
                base_session_id=session_id,
                generation_id="ocg_dead_v1",
                attempt_id=ATTEMPT_ID,
                logical_turn_id=turn_id_2,
            )
            h2 = _build_restore_harness({"oc_5484_2": poll2}, client2, monkeypatch)
            h2.agent.controller.session_turns = session_turns
            not_written_spy = AsyncMock(return_value=True)
            monkeypatch.setattr(session_turns, "reconcile_start_attempt_not_written", not_written_spy)

            assert await h2.agent.restore_active_polls() == 0
            # Must NOT call reconcile_start_attempt_not_written (no replay of written V1 user message).
            assert not_written_spy.await_count == 0
            # Matched durable dispatch_text accepts the V1 user-only start and settles interrupted.
            assert h2.removed == ["oc_5484_2"]
            assert len(h2.failures_emitted) == 1

            # Case 3 (cyhhao item 4): V2 poll with stale V1 continuity checkpoint still retires missing_start.
            turn_id_3 = "turn_r3_v2_stale_v1_ckpt"
            with engine.begin() as conn:
                init_del_3 = delivery_store.insert_delivery(
                    conn,
                    delivery_id="del_init_5484_3",
                    session_id=session_id,
                    priority="p3",
                    state="queued",
                    snapshot=delivery_store.message_snapshot(
                        scope_id=None,
                        session_id=session_id,
                        platform="avibe",
                        author="user",
                        source="human",
                        text="v2 unwritten start",
                    ),
                    dispatch_text="v2 unwritten start",
                )
                assert session_turns._claim_start_batch(
                    conn,
                    owner=SimpleNamespace(
                        session_id=session_id,
                        backend="opencode",
                        session_anchor=session_id,
                        workdir="/tmp/work",
                        admitted=True,
                        identity=None,
                    ),
                    turn_id=turn_id_3,
                    session_id=session_id,
                    backend="opencode",
                    deliveries=[init_del_3],
                    dispatch_text="v2 unwritten start",
                ) is not None
                t3 = delivery_store.get_turn(conn, turn_id_3)
                assert t3 is not None
                t3_start_aid = str(t3["start_attempt_id"])
            routes_empty_3 = [
                ("GET", "/api/session/oc_5484_3/message", lambda _r: web.json_response({"data": [], "cursor": {}})),
                ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
                ("GET", "/api/session/oc_5484_3/inbox", lambda _r: web.json_response({"data": []})),
            ]
            async with _loopback_v2_client(routes_empty_3, generation_id="ocg_v2_rep3") as client3:
                poll3 = _make_poll(
                    opencode_session_id="oc_5484_3",
                    base_session_id=session_id,
                    generation_id="ocg_dead_v2_3",
                    attempt_id=t3_start_aid,
                    logical_turn_id=turn_id_3,
                )
                poll3.processing_indicator["opencode_protocol"] = PROTOCOL_V2
                h3 = _build_restore_harness({"oc_5484_3": poll3}, client3, monkeypatch)
                h3.agent.controller.session_turns = session_turns
                h3.agent._restored_poll_continuity_checkpoint = lambda _p: {"protocol": PROTOCOL_V1}  # type: ignore[method-assign]
                assert await h3.agent.restore_active_polls() == 0
                assert h3.removed == ["oc_5484_3"]

    asyncio.run(_run())


def test_r3_5490_item3_inbox_only_start_cancels_and_requeues_unaccepted_start(
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: When a start attempt is found only in V2 /inbox (unconsumed) on a
    dead+idle V2 generation while the Turn is still 'starting', restore cancels that
    exact inbox item, verifies absence from /inbox and /message, and retires via
    reconcile_start_attempt_not_written so the start delivery is requeued cleanly.

    Regression: Inbox-only starts were materialized and settled as interrupted with
    no human retry message instead of cancelling the inbox item and requeuing.
    Gap: No existing test exercised an inbox-only start on a dead+idle V2 replacement.
    """
    from sqlalchemy import update
    from storage import message_deliveries as delivery_store
    from storage.models import agent_sessions

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id = "turn_r3_inbox_start_1"
    start_inbox_id = ATTEMPT_MSG_ID

    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == session_id)
            .values(agent_name="opencode", agent_backend="opencode", workdir="/tmp/work")
        )
        init_del = delivery_store.insert_delivery(
            conn,
            delivery_id="del_init_ibs_1",
            session_id=session_id,
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id=session_id,
                platform="avibe",
                author="user",
                source="human",
                text="inbox only start",
            ),
            dispatch_text="inbox only start",
        )
        claimed = session_turns._claim_start_batch(
            conn,
            owner=SimpleNamespace(
                session_id=session_id,
                backend="opencode",
                session_anchor=session_id,
                workdir="/tmp/work",
                admitted=True,
                identity=None,
            ),
            turn_id=turn_id,
            session_id=session_id,
            backend="opencode",
            deliveries=[init_del],
            dispatch_text="inbox only start",
        )
        assert claimed is not None
        turn_row = delivery_store.get_turn(conn, turn_id)
        assert turn_row is not None
        start_attempt_id = str(turn_row["start_attempt_id"])
        start_inbox_id = "msg_" + start_attempt_id.removeprefix("atm_")

    inbox_state = [
        {"id": start_inbox_id, "payload": {"metadata": {"avibeAttempt": start_attempt_id}}}
    ]
    deleted_ids: list[str] = []

    async def _delete_inbox(request: web.Request) -> web.Response:
        iid = request.match_info["inbox_id"]
        deleted_ids.append(iid)
        inbox_state[:] = [item for item in inbox_state if item.get("id") != iid]
        return web.Response(status=204)

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_ibs_1/message", lambda _r: web.json_response({"data": [], "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_ibs_1/inbox", lambda _r: web.json_response({"data": list(inbox_state)})),
            ("DELETE", "/api/session/oc_ibs_1/inbox/{inbox_id}", _delete_inbox),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_rep") as client:
            poll = _make_poll(
                opencode_session_id="oc_ibs_1",
                base_session_id=session_id,
                generation_id="ocg_dead_orig",
                attempt_id=start_attempt_id,
                logical_turn_id=turn_id,
            )
            poll.processing_indicator["opencode_protocol"] = PROTOCOL_V2
            h = _build_restore_harness({"oc_ibs_1": poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )

            assert await h.agent.restore_active_polls() == 0
            assert deleted_ids == [start_inbox_id]
            assert inbox_state == []
            assert h.removed == ["oc_ibs_1"]
            assert h.failures_emitted == []
            with engine.connect() as conn:
                init_row = delivery_store.get_delivery(conn, "del_init_ibs_1")
            assert init_row is not None and init_row["state"] in {"queued", "claimed"}

    asyncio.run(_run())


def test_r3_5490_item4_dead_v1_unwritten_steer_requeues_without_stalling_session(
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: On a dead+idle V1-on-V1 restore, an unresolved steer absent from
    refreshed post-baseline V1 /message history settles via NOT_ACTIVE -> queued
    so the V1 Session delivers its completed reply and does not stall forever.

    Regression: V1 restores always returned UNKNOWN for absent steers, holding the
    completed reply and blocking every later queued input indefinitely.
    Gap: Existing F1 tests only verified V2-on-V2 unwritten steer recovery.
    """
    from storage import message_deliveries as delivery_store

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id = "turn_r3_v1_unwritten_1"
    steer_attempt_id = "atm_" + ("33445566" * 4)

    _seed_durable_turn_with_steer(
        session_turns,
        engine,
        session_id=session_id,
        turn_id=turn_id,
        oc_sid="oc_v1_unw_1",
        init_delivery_id="del_init_v1_unw_1",
        steer_delivery_id="del_steer_v1_unw_1",
        steer_attempt_id=steer_attempt_id,
        steer_text="unwritten v1 steer",
    )

    rows_desc = [
        {
            "id": "msg_v1_done",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 2001, "completed": 2002},
            "content": [{"type": "text", "text": "V1_OFFLINE_REPLY"}],
        },
        {
            "id": ATTEMPT_MSG_ID,
            "type": "user",
            "time": {"created": 2000},
            "text": "initial task",
            "metadata": {"avibeAttempt": ATTEMPT_ID},
        },
    ]

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_v1_unw_1/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_v1_replacement") as client:
            client.protocol = PROTOCOL_V1
            poll = _make_poll(
                opencode_session_id="oc_v1_unw_1",
                base_session_id=session_id,
                generation_id="ocg_v1_dead",
                attempt_id=ATTEMPT_ID,
                logical_turn_id=turn_id,
            )
            poll.processing_indicator["opencode_protocol"] = PROTOCOL_V1
            h = _build_restore_harness({"oc_v1_unw_1": poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )

            async def _emit_and_complete(_ctx, txt, **kw):
                h.results_emitted.append((txt, kw))
                session_turns._terminalize_durable_turn(
                    turn_id,
                    "completed",
                    settled_by="terminal_result",
                    evidence_kind="terminal_result",
                    evidence={"test": True},
                )

            h.agent.emit_result_message = _emit_and_complete  # type: ignore[method-assign]

            assert await h.agent.restore_active_polls() == 0
            assert h.removed == ["oc_v1_unw_1"]
            assert [txt for txt, _ in h.results_emitted] == ["V1_OFFLINE_REPLY"]
            with engine.connect() as conn:
                final_turn = delivery_store.get_turn(conn, turn_id)
                final_steer = delivery_store.get_delivery(conn, "del_steer_v1_unw_1")
            assert final_turn is not None and final_turn["state"] == "terminal"
            assert final_steer is not None and final_steer["state"] in {"queued", "claimed"}

    asyncio.run(_run())


def test_r3_accepted_inbox_only_start_crash_after_delete_resumes_interrupted_settlement(
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: When an inbox-only start is already durably accepted (Turn 'active'),
    restore persists pending_delete BEFORE DELETE /inbox/:id. If a crash or transient
    history-read failure occurs after DELETE, the next restore (now seeing empty
    /inbox and empty /message) recognizes the recorded cancellation intent, finalizes
    undelivered_cancelled, settles the Turn as interrupted with the explicit resend
    notice, and retires the poll instead of wedging in missing_start forever.

    Regression: Without pre-DELETE intent on accepted starts, retry after DELETE
    entered missing_start -> reconcile_start_attempt_not_written refused -> poll
    wedged forever blocking subsequent turns.
    Gap: Existing inbox-only start test only covered unaccepted ('starting') starts.
    """
    import json
    from sqlalchemy import update
    from storage import message_deliveries as delivery_store
    from storage.models import agent_sessions

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id = "turn_r3_acc_start_retry_1"

    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == session_id)
            .values(agent_name="opencode", agent_backend="opencode", workdir="/tmp/work")
        )
        init_del = delivery_store.insert_delivery(
            conn,
            delivery_id="del_init_asr_1",
            session_id=session_id,
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id=session_id,
                platform="avibe",
                author="user",
                source="human",
                text="accepted inbox only start",
            ),
            dispatch_text="accepted inbox only start",
        )
        assert session_turns._claim_start_batch(
            conn,
            owner=SimpleNamespace(
                session_id=session_id,
                backend="opencode",
                session_anchor=session_id,
                workdir="/tmp/work",
                admitted=True,
                identity=None,
            ),
            turn_id=turn_id,
            session_id=session_id,
            backend="opencode",
            deliveries=[init_del],
            dispatch_text="accepted inbox only start",
        ) is not None
        turn_row = delivery_store.get_turn(conn, turn_id)
        assert turn_row is not None
        start_attempt_id = str(turn_row["start_attempt_id"])
        start_inbox_id = "msg_" + start_attempt_id.removeprefix("atm_")

    inbox_state = [
        {"id": start_inbox_id, "payload": {"metadata": {"avibeAttempt": start_attempt_id}}}
    ]
    pre_delete_dispositions: list[str] = []
    fail_next_message_read = False

    async def _message_handler(_req: web.Request) -> web.Response:
        nonlocal fail_next_message_read
        if fail_next_message_read:
            fail_next_message_read = False
            return web.Response(status=500, text="crash after accepted start delete")
        return web.json_response({"data": [], "cursor": {}})

    async def _delete_inbox(request: web.Request) -> web.Response:
        nonlocal fail_next_message_read
        with engine.connect() as conn:
            row = delivery_store.get_delivery(conn, "del_init_asr_1")
        events = json.loads(row["delivery_history_json"])["events"] if row else []
        pre_delete_dispositions.extend(
            str(ev.get("disposition"))
            for ev in events
            if ev.get("kind") == "steer_inbox_cancellation"
        )
        iid = request.match_info["inbox_id"]
        inbox_state[:] = [item for item in inbox_state if item.get("id") != iid]
        fail_next_message_read = True
        return web.Response(status=204)

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_asr_1/message", _message_handler),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_asr_1/inbox", lambda _r: web.json_response({"data": list(inbox_state)})),
            ("DELETE", "/api/session/oc_asr_1/inbox/{inbox_id}", _delete_inbox),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_rep") as client:
            poll = _make_poll(
                opencode_session_id="oc_asr_1",
                base_session_id=session_id,
                generation_id="ocg_dead_orig",
                attempt_id=start_attempt_id,
                logical_turn_id=turn_id,
            )
            poll.processing_indicator["opencode_protocol"] = PROTOCOL_V2
            h = _build_restore_harness({"oc_asr_1": poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )
            # Materialize start acceptance so Turn is 'active' before restore runs.
            assert await h.agent._reconcile_readonly_start_acceptance(
                poll,
                logical_turn_id=turn_id,
                start_attempt_id=start_attempt_id,
                start_attempt_found=True,
            )

            # Pass 1 records pending_delete before DELETE, then hits transient 500 -> deferred.
            assert await h.agent.restore_active_polls() == 0
            assert pre_delete_dispositions == ["pending_delete"]
            assert inbox_state == []
            assert h.removed == []

            # Pass 2 sees empty inbox & history -> resumes interrupted settlement via recorded intent.
            assert await h.agent.restore_active_polls() == 0
            assert h.removed == ["oc_asr_1"]
            assert h.results_emitted == []
            assert len(h.failures_emitted) == 1
            assert "not delivered" in str(h.failures_emitted[0])

            with engine.connect() as conn:
                final_turn = delivery_store.get_turn(conn, turn_id)
                final_init = delivery_store.get_delivery(conn, "del_init_asr_1")
            assert final_turn is not None and final_turn["state"] == "terminal"
            assert final_init is not None and final_init["state"] == "accepted"
            cancel_events = [
                ev
                for ev in json.loads(final_init["delivery_history_json"])["events"]
                if ev.get("kind") == "steer_inbox_cancellation"
            ]
            assert [ev["disposition"] for ev in cancel_events] == [
                "pending_delete",
                "undelivered_cancelled",
            ]

    asyncio.run(_run())


def test_r3_explicit_stop_serializes_with_initial_prompt_async_both_ways() -> None:
    """Contract: Explicit Stop serializes with initial prompt_async via _PromptDispatchFence:
    (1) Stop arriving before prompt_async starts blocks dispatch (no orphan native run)
        and cancels local setup cleanly without calling abort_session.
    (2) Stop arriving while prompt_async is in flight waits for prompt_async to finish,
        then calls abort_session strictly after prompt_async; succeeds -> cancels task,
        declined (False) -> refuses without cancelling task (no false stopped).

    Regression: Moving cancellation after abort_session without fencing initial dispatch
    allowed Stop's abort RPC to finish before prompt_async was submitted, leaving an
    orphan native run without polling.
    Gap: Existing Stop tests only exercised Stop after _steering_states was registered.
    """
    from modules.agents.opencode.agent import OpenCodeAgent, _PromptDispatchFence

    async def _run() -> None:
        # Way 1: Stop arrives BEFORE prompt_async starts.
        agent1 = object.__new__(OpenCodeAgent)
        agent1._steering_states = {}
        agent1._prompt_dispatch_fences = {}
        agent1._user_stopped_sessions = set()
        agent1._session_generations = {}
        events1: list[str] = []
        setup_ready = asyncio.Event()
        proceed_to_prompt = asyncio.Event()

        class _Server1:
            async def abort_session(self, _sid: str, _dir: str) -> bool:
                events1.append("abort")
                return True

        agent1._session_generations["ses_pre"] = _Server1()

        async def _turn_pre() -> None:
            fence = _PromptDispatchFence(task=asyncio.current_task())
            agent1._prompt_dispatch_fences["ses_pre"] = fence
            setup_ready.set()
            await proceed_to_prompt.wait()
            async with fence.lock:
                if fence.stopped:
                    raise asyncio.CancelledError()
                fence.dispatched = True
                events1.append("prompt_async")

        task1 = asyncio.create_task(_turn_pre())
        await setup_ready.wait()
        stopped1 = await agent1._abort_active_request(
            "ses_pre", task1, ("oc_1", "/tmp", "k1"), explicit_stop=True
        )
        proceed_to_prompt.set()
        with pytest.raises(asyncio.CancelledError):
            await task1
        assert stopped1 is True
        assert "ses_pre" in agent1._user_stopped_sessions
        assert events1 == []  # Neither abort nor orphan prompt_async ran.

        # Way 2a: Stop arrives WHILE prompt_async is in flight, abort succeeds.
        for abort_ok in (True, False):
            agent2 = object.__new__(OpenCodeAgent)
            agent2._steering_states = {}
            agent2._prompt_dispatch_fences = {}
            agent2._user_stopped_sessions = set()
            agent2._session_generations = {}
            events2: list[str] = []
            prompt_entered = asyncio.Event()
            release_prompt = asyncio.Event()
            after_prompt_done = asyncio.Event()

            class _Server2:
                async def abort_session(self, _sid: str, _dir: str) -> bool:
                    events2.append("abort")
                    return abort_ok

            agent2._session_generations["ses_mid"] = _Server2()

            async def _turn_mid() -> str:
                fence = _PromptDispatchFence(task=asyncio.current_task())
                agent2._prompt_dispatch_fences["ses_mid"] = fence
                async with fence.lock:
                    if fence.stopped:
                        raise asyncio.CancelledError()
                    fence.dispatched = True
                    events2.append("prompt_start")
                    prompt_entered.set()
                    await release_prompt.wait()
                    events2.append("prompt_end")
                after_prompt_done.set()
                await asyncio.sleep(0.05)
                return "survived"

            task2 = asyncio.create_task(_turn_mid())
            await prompt_entered.wait()
            stop_task = asyncio.create_task(
                agent2._abort_active_request(
                    "ses_mid", task2, ("oc_2", "/tmp", "k2"), explicit_stop=True
                )
            )
            await asyncio.sleep(0.02)
            assert not stop_task.done()  # Serialized behind in-flight prompt_async.
            release_prompt.set()
            stopped2 = await stop_task
            assert events2 == ["prompt_start", "prompt_end", "abort"]
            if abort_ok:
                assert stopped2 is True
                assert "ses_mid" in agent2._user_stopped_sessions
                with pytest.raises(asyncio.CancelledError):
                    await task2
            else:
                assert stopped2 is False
                assert "ses_mid" not in agent2._user_stopped_sessions
                assert await task2 == "survived"

    asyncio.run(_run())


def _legacy_attempts(monkeypatch, tmp_path, sid, mapping, directory="/tmp/work"):
    """Build the retained V1 tables independently of V2 HTTP history."""
    import sqlite3
    from contextlib import closing

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    db = tmp_path / "opencode" / "opencode.db"
    db.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS session(id TEXT PRIMARY KEY, directory TEXT);
            CREATE TABLE IF NOT EXISTS message(id TEXT PRIMARY KEY, session_id TEXT, data TEXT);
            CREATE TABLE IF NOT EXISTS part(id TEXT PRIMARY KEY, session_id TEXT, message_id TEXT);
        """)
        conn.execute("INSERT INTO session VALUES (?,?)", (sid, directory))
        for attempt, mid in mapping.items():
            conn.execute("INSERT INTO message VALUES (?,?,?)", (mid, sid, '{"role":"user"}'))
            conn.execute("INSERT INTO part VALUES (?,?,?)", ("prt_" + attempt[4:], sid, mid))
        conn.commit()
    return db


def test_pending_steer_lookup_seeks_target_turn(managers):
    """An empty restore must not scan historical deliveries as the database grows."""
    from sqlalchemy import event

    turns, _, engine, *_ = managers
    plans = []

    def explain(_conn, cursor, sql, params, *_):
        if "FROM message_deliveries" in sql:
            plans.extend(row[3] for row in cursor.execute("EXPLAIN QUERY PLAN " + sql, params))

    event.listen(engine, "before_cursor_execute", explain)
    try:
        assert asyncio.run(turns.pending_steer_ids_for_turn_async("empty")) == set()
    finally:
        event.remove(engine, "before_cursor_execute", explain)
    assert len(plans) == 1 and "SEARCH message_deliveries" in plans[0] and "current_target_turn_id=?" in plans[0], plans


def test_legacy_lookup_reads_wal_by_primary_key_in_the_requested_session(tmp_path, monkeypatch):
    """The ordinary restore fixture closes its writer and cannot expose stale immutable reads or scans."""
    import sqlite3
    from contextlib import closing
    from modules.agents.native_sessions.opencode import OpenCodeNativeSessionProvider

    db = _legacy_attempts(monkeypatch, tmp_path, "one", {})
    provider = OpenCodeNativeSessionProvider()
    traced = []
    connect = sqlite3.connect

    def reader(path, **kwargs):
        assert path.endswith("?mode=ro") and kwargs["uri"] and kwargs["timeout"] < 1
        conn = connect(path, **kwargs)
        conn.set_trace_callback(traced.append)
        return conn

    with closing(connect(db)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("INSERT INTO message VALUES ('old','one',?)", ('{"role":"user"}',))
        writer.execute("INSERT INTO part VALUES ('part1','one','old')")
        writer.commit()
        monkeypatch.setattr(sqlite3, "connect", reader)
        parts = {ATTEMPT_ID: "part1"}
        assert provider.legacy_message_ids("/tmp/work", "one", parts) == {ATTEMPT_ID: "old"}
        assert not provider.legacy_message_ids("/tmp/work", "two", parts)
        assert not provider.legacy_message_ids("/other", "one", parts)
        sql = next(stmt for stmt in traced if "FROM part" in stmt)
        plan = [row[3] for row in writer.execute("EXPLAIN QUERY PLAN " + sql)]
        assert len(plan) == 3 and all("SEARCH" in step and "id=?" in step for step in plan), plan


@pytest.mark.parametrize(
    "case",
    ["unwritten_suffix", "unwritten_repeated", "consumed_repeated", "ambiguous_extra_user", "accepted_unknown",
     "missing_table", "missing_db", "locked", "stable", "only_second", "both", "neither", "conflict", "duplicate", "baseline", "missing_boundary"],
)
def test_r3_cross_version_v1_user_matching_no_suffix_no_reuse_and_ambiguous_guard(
    case: str,
    managers,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Identical bodies cannot distinguish a missing steer from a persisted one."""
    import sqlite3
    from sqlalchemy import update
    from storage import message_deliveries as delivery_store
    from storage.models import agent_sessions

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    attachments = _notes_attachment(engine, tmp_path) if case == "accepted_unknown" else []
    turn_id = f"turn_r3_cv_match_{case}"
    oc_sid = f"oc_cv_{case}"
    steer_attempt_id = "atm_" + "d" * 32
    steer_text = "不要继续" if "repeated" in case else "继续"

    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == session_id)
            .values(agent_name="opencode", agent_backend="opencode", workdir="/tmp/work")
        )
        init_del = delivery_store.insert_delivery(
            conn,
            delivery_id=f"del_init_cv_{case}",
            session_id=session_id,
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id=session_id,
                platform="avibe",
                author="user",
                source="human",
                text="不要继续",
            ),
            dispatch_text="不要继续",
        )
        assert session_turns._claim_start_batch(
            conn,
            owner=SimpleNamespace(
                session_id=session_id,
                backend="opencode",
                session_anchor=session_id,
                workdir="/tmp/work",
                admitted=True,
                identity=None,
            ),
            turn_id=turn_id,
            session_id=session_id,
            backend="opencode",
            deliveries=[init_del],
            dispatch_text="不要继续",
        ) is not None
        steer_ids = [steer_attempt_id]
        if case in {"only_second", "both", "neither"}:
            steer_ids.append("atm_" + "e" * 32)
        for index, aid in enumerate(steer_ids):
            delivery_store.insert_delivery(
                conn,
                delivery_id=f"del_steer_cv_{case}_{index}",
                session_id=session_id,
                priority="p3",
                state="steering",
                snapshot=delivery_store.message_snapshot(
                    scope_id=None,
                    session_id=session_id,
                    platform="avibe",
                    author="user",
                    source="user",
                    content={"attachments": attachments},
                    text=steer_text,
                ),
                dispatch_text=steer_text,
                current_attempt_id=aid,
                current_attempt_kind="steer",
                current_target_turn_id=turn_id,
                current_expected_native_turn_id=f"opencode:{oc_sid}:ocg_dead_v1",
            )

    rows_desc: list[dict[str, Any]] = [
        {
            "id": "msg_asst_done",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 2010, "completed": 2011},
            "content": [{"type": "text", "text": "DONE_REPLY"}],
        },
    ]
    if case == "consumed_repeated":
        rows_desc.append({"id": "second", "type": "user", "time": {"created": 2005}, "text": "不要继续"})
    elif case in {"ambiguous_extra_user", "accepted_unknown"}:
        rows_desc.append({"id": "second", "type": "user", "time": {"created": 2005}, "text": "其他内容"})
    rows_desc.append({"id": "first", "type": "user", "time": {"created": 2000}, "text": "不要继续"})

    mapping = {ATTEMPT_ID: "first"}
    if case == "consumed_repeated":
        mapping[steer_attempt_id] = "second"
        rows_desc[1]["text"] = "rendered differently"
    if case in {"only_second", "both"}:
        for aid in (steer_ids if case == "both" else steer_ids[1:]):
            mapping[aid] = "old_" + aid
            rows_desc.insert(1, {"id": mapping[aid], "type": "user", "text": steer_text})
    db = _legacy_attempts(monkeypatch, tmp_path, oc_sid, mapping)
    if case == "missing_db":
        db.unlink()
    if case == "missing_table":
        with sqlite3.connect(db) as conn:
            conn.execute("DROP TABLE part")
        conn.close()
    if case in {"stable", "duplicate", "conflict"}:
        rows_desc[-1]["id"] = ATTEMPT_MSG_ID
        rows_desc.insert(1, {"id": "msg_" + "d" * 32, "type": "user", "text": "不要继续"})
        if case == "conflict":
            rows_desc[1]["metadata"] = {"avibeAttempt": ATTEMPT_ID}
        if case == "duplicate":
            rows_desc.insert(1, {"id": "extra", "type": "user", "metadata": {"avibeAttempt": steer_attempt_id}})
    if case == "baseline":
        rows_desc.append({"id": "msg_" + "d" * 32, "type": "user", "text": "继续"})

    async def _run() -> None:
        routes = [
            ("GET", f"/api/session/{oc_sid}/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", f"/api/session/{oc_sid}/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_v2_rep") as client:
            poll = _make_poll(
                opencode_session_id=oc_sid,
                base_session_id=session_id,
                generation_id="ocg_dead_v1",
                attempt_id=ATTEMPT_ID,
                logical_turn_id=turn_id,
            )
            poll.processing_indicator["opencode_protocol"] = PROTOCOL_V1
            if case in {"baseline", "missing_boundary"}:
                poll.baseline_message_ids = ["msg_" + "d" * 32]
            if case in {"stable", "duplicate", "conflict"}:
                poll.processing_indicator["opencode_stable_start_id"] = True
            h = _build_restore_harness({oc_sid: poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )

            async def _emit_and_complete(_ctx, txt, **kw):
                h.results_emitted.append((txt, kw))
                session_turns._terminalize_durable_turn(
                    turn_id,
                    "completed",
                    settled_by="terminal_result",
                    evidence_kind="terminal_result",
                    evidence={"test": True},
                )

            h.agent.emit_result_message = _emit_and_complete  # type: ignore[method-assign]

            if case == "accepted_unknown":
                assert await h.agent._reconcile_readonly_start_acceptance(
                    poll, logical_turn_id=turn_id, start_attempt_id=ATTEMPT_ID, start_attempt_found=True,
                )
            # The real failure emitter ends the Turn before restore's fallback
            # terminal write. A mocked emitter misses the stranded FIFO fence.
            from core.backend_failure import emit_backend_failure

            monkeypatch.setattr(poll_loop_mod, "emit_backend_failure", emit_backend_failure)

            async def dispatch(ctx, kind, text, **options):
                if kind == "notify":
                    h.failures_emitted.append((text, options))
                    return "notice"
                assert kind == "result" and options["is_error"]
                session_turns.on_terminal_result(
                    ctx, is_error=True, terminal_evidence={
                        "terminal_error": options["terminal_error"],
                        "output_provenance": options["output"].provenance(ctx),
                    },
                )
                session_turns.on_terminal_delivery_complete(ctx)

            h.agent.controller.emit_agent_message = dispatch

            if case == "locked":
                lock = sqlite3.connect(db)
                try:
                    lock.execute("BEGIN EXCLUSIVE")
                    task = asyncio.create_task(h.agent.restore_active_polls())
                    await asyncio.sleep(0.03)
                    assert not task.done()
                    assert await task == 0
                    assert oc_sid in h.agent._polls_awaiting_restore
                    assert not h.failures_emitted and not h.removed and not h.results_emitted
                finally:
                    lock.close()
            assert await h.agent.restore_active_polls() == 0
            if case == "missing_boundary":
                assert oc_sid in h.agent._polls_awaiting_restore
                assert not h.failures_emitted and not h.removed and not h.results_emitted
                return
            with engine.connect() as conn:
                steer_row = delivery_store.get_delivery(conn, f"del_steer_cv_{case}_0")
                if len(steer_ids) > 1:
                    second = delivery_store.get_delivery(conn, f"del_steer_cv_{case}_1")
                    assert second["state"] in ({"queued", "claimed"} if case == "neither" else {"accepted"})
            assert steer_row is not None
            if case in {"unwritten_suffix", "unwritten_repeated", "baseline", "locked", "only_second", "neither"}:
                assert steer_row["state"] in {"queued", "claimed"}
                assert h.removed == [oc_sid]
                assert [txt for txt, _ in h.results_emitted] == ["DONE_REPLY"]
            elif case in {"consumed_repeated", "stable", "both"}:
                assert steer_row["state"] == "accepted"
                assert h.removed == [oc_sid]
                assert [txt for txt, _ in h.results_emitted] == ["DONE_REPLY"]
            else:
                assert steer_row["state"] == "retired"
                if case == "accepted_unknown":
                    _check_unconfirmed(_engine_b, steer_row["id"], steer_text, attachments)
                assert h.removed == [oc_sid]
                assert not h.results_emitted
                assert len(h.failures_emitted) == 1
                notice, options = h.failures_emitted[0]
                assert "wasn’t resent automatically" in notice
                assert options["output"].idempotency_key == f"backend-failure:lost-generation:{oc_sid}:{turn_id}"
                with engine.connect() as conn:
                    assert delivery_store.active_turn(conn, session_id) is None
                    initial = delivery_store.get_delivery(conn, f"del_init_cv_{case}")
                    if case == "accepted_unknown":
                        assert initial["state"] == "accepted"
                    else:
                        assert initial["state"] == "retired"
                        assert "unknown" in initial["delivery_history_json"]
                assert await h.agent.restore_active_polls() == 0
                assert len(h.failures_emitted) == 1
                if case == "missing_db":
                    # Simulate restart after durable settlement but before poll deletion.
                    restarted = _build_restore_harness({oc_sid: poll}, client, monkeypatch)
                    restarted.agent.controller.session_turns = session_turns
                    assert await restarted.agent.restore_active_polls() == 0
                    assert not restarted.failures_emitted and restarted.removed == [oc_sid]
                with engine.begin() as conn:
                    new = delivery_store.insert_delivery(
                        conn, delivery_id="next", session_id=session_id, priority="p3", state="queued",
                        snapshot=delivery_store.message_snapshot(
                            scope_id=None, session_id=session_id, platform="avibe",
                            author="user", source="human", text="next",
                        ), dispatch_text="next",
                    )
                    assert session_turns._claim_start_batch(
                        conn, owner=SimpleNamespace(
                            session_id=session_id, backend="opencode", session_anchor=session_id,
                            workdir="/tmp/work", admitted=True, identity=None,
                        ), turn_id="next_turn", session_id=session_id, backend="opencode",
                        deliveries=[new], dispatch_text="next",
                    ) is not None

    asyncio.run(_run())


def test_r3_stop_rechecks_steering_owner_after_abort_handoff_preserving_natural_result() -> None:
    """Contract: If Stop captures _PromptDispatchFence while state=None, and _run_turn
    installs _steering_states and sets closing=True (natural result winning) while
    abort_session is in flight, Stop rechecks _steering_states under state.lock after
    abort_session and returns False without cancelling the task or adding stop intent.

    Regression: Checking the stale state=None snapshot after abort_session cancelled
    natural result delivery and reported STOPPED.
    Gap: Existing fence test did not exercise fence->steering_state handoff during abort.
    """
    from modules.agents.opencode.agent import (
        OpenCodeAgent,
        _OpenCodeSteerState,
        _PromptDispatchFence,
    )

    async def _run() -> None:
        agent = object.__new__(OpenCodeAgent)
        agent._steering_states = {}
        agent._prompt_dispatch_fences = {}
        agent._user_stopped_sessions = set()
        agent._session_generations = {}
        abort_entered = asyncio.Event()
        release_abort = asyncio.Event()

        class _Server:
            async def abort_session(self, _sid: str, _dir: str) -> bool:
                abort_entered.set()
                await release_abort.wait()
                return True

        agent._session_generations["ses_ho"] = _Server()

        async def _turn() -> str:
            await asyncio.sleep(0.2)
            return "natural_result"

        task = asyncio.create_task(_turn())
        fence = _PromptDispatchFence(task=task, dispatched=True)
        agent._prompt_dispatch_fences["ses_ho"] = fence

        stop_task = asyncio.create_task(
            agent._abort_active_request(
                "ses_ho", task, ("oc_ho", "/tmp", "k"), explicit_stop=True
            )
        )
        await abort_entered.wait()
        # Simulate _run_turn installing steer_state and winning natural completion during abort.
        steer_state = _OpenCodeSteerState(
            task=task,
            base_session_id="ses_ho",
            target_session_id="ses_ho",
            logical_turn_id="turn_ho",
            native_session_id="oc_ho",
            directory="/tmp",
            agent=None,
            model=None,
            reasoning_effort=None,
            system=None,
            baseline_message_ids=set(),
            generation=agent._session_generations["ses_ho"],
            closing=True,
        )
        agent._steering_states["ses_ho"] = steer_state
        agent._prompt_dispatch_fences.pop("ses_ho", None)
        release_abort.set()

        stopped = await stop_task
        assert stopped is False
        assert "ses_ho" not in agent._user_stopped_sessions
        assert await task == "natural_result"

    asyncio.run(_run())


def test_r3_v1_on_v2_merged_deliveries_and_now_prefix_match_without_replay_or_wedge(
    tmp_path,
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each merged steer has one identity shared by its siblings, independent of rendered headers."""
    from core.agent_input import AgentInputMetadata
    from sqlalchemy import update
    from storage import message_deliveries as delivery_store
    from storage.models import agent_sessions

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id = "turn_r3_merged_now_1"
    oc_sid = "oc_merged_now_1"
    acc_attempt_id = "atm_" + ("10101010" * 4)
    unres_attempt_id = "atm_" + ("20202020" * 4)

    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == session_id)
            .values(agent_name="opencode", agent_backend="opencode", workdir="/tmp/work")
        )
        init_del = delivery_store.insert_delivery(
            conn,
            delivery_id="del_init_mn_1",
            session_id=session_id,
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id=session_id,
                platform="avibe",
                author="user",
                source="human",
                text="initial prompt",
            ),
            dispatch_text="initial prompt",
        )
        assert session_turns._claim_start_batch(
            conn,
            owner=SimpleNamespace(
                session_id=session_id,
                backend="opencode",
                session_anchor=session_id,
                workdir="/tmp/work",
                admitted=True,
                identity=None,
            ),
            turn_id=turn_id,
            session_id=session_id,
            backend="opencode",
            deliveries=[init_del],
            dispatch_text="initial prompt",
        ) is not None
        # Two deliveries merged into ONE accepted steer attempt.
        for idx, text in enumerate(("batch A1", "batch A2"), start=1):
            delivery_store.insert_delivery(
                conn,
                delivery_id=f"del_acc_mn_{idx}",
                session_id=session_id,
                priority="p3",
                state="steering",
                snapshot=delivery_store.message_snapshot(
                    scope_id=None,
                    session_id=session_id,
                    platform="avibe",
                    author="user",
                    source="human",
                    text=text,
                ),
                dispatch_text=text,
                current_attempt_id=acc_attempt_id,
                current_attempt_kind="steer",
                current_target_turn_id=turn_id,
                current_expected_native_turn_id=f"opencode:{oc_sid}:ocg_dead_v1",
            )
        delivery_store.materialize_steer_acceptance(
            conn,
            leader_delivery_id="del_acc_mn_1",
            expected_attempt_id=acc_attempt_id,
            turn_id=turn_id,
            evidence={"kind": "merged_batch"},
        )
        # Two sibling deliveries merged into ONE unresolved follow-up attempt.
        for idx, text in enumerate(("line one", "line two"), start=1):
            delivery_store.insert_delivery(
                conn,
                delivery_id=f"del_unres_mn_{idx}",
                session_id=session_id,
                priority="p3",
                state="steering",
                snapshot=delivery_store.message_snapshot(
                    scope_id=None,
                    session_id=session_id,
                    platform="avibe",
                    author="user",
                    source="human",
                    text=text,
                ),
                dispatch_text=text,
                current_attempt_id=unres_attempt_id,
                current_attempt_kind="steer",
                current_target_turn_id=turn_id,
                current_expected_native_turn_id=f"opencode:{oc_sid}:ocg_dead_v1",
            )

    cfg = SimpleNamespace(include_time_info=True, include_user_info=False)
    meta = AgentInputMetadata(workbench_owner=True)
    rendered_start = meta.render("initial prompt", cfg)
    rendered_acc = meta.render("batch A1\nbatch A2", cfg)
    rendered_unres = meta.render("line one\nline two", cfg)
    assert rendered_unres.startswith("[Now: ")
    _legacy_attempts(monkeypatch, tmp_path, oc_sid, {
        ATTEMPT_ID: "msg_u0", acc_attempt_id: "msg_u1", unres_attempt_id: "msg_u2",
    })

    rows_desc = [
        {
            "id": "msg_asst_final",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 2010, "completed": 2011},
            "content": [{"type": "text", "text": "MERGED_REPLY"}],
        },
        {"id": "msg_u2", "type": "user", "time": {"created": 2005}, "text": rendered_unres},
        {"id": "msg_u1", "type": "user", "time": {"created": 2002}, "text": rendered_acc},
        {"id": "msg_u0", "type": "user", "time": {"created": 2000}, "text": rendered_start},
    ]

    async def _run() -> None:
        routes = [
            ("GET", f"/api/session/{oc_sid}/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", f"/api/session/{oc_sid}/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_v2_rep") as client:
            poll = _make_poll(
                opencode_session_id=oc_sid,
                base_session_id=session_id,
                generation_id="ocg_dead_v1",
                attempt_id=ATTEMPT_ID,
                logical_turn_id=turn_id,
            )
            poll.processing_indicator["opencode_protocol"] = PROTOCOL_V1
            h = _build_restore_harness({oc_sid: poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )

            async def _emit_and_complete(_ctx, txt, **kw):
                h.results_emitted.append((txt, kw))
                session_turns._terminalize_durable_turn(
                    turn_id,
                    "completed",
                    settled_by="terminal_result",
                    evidence_kind="terminal_result",
                    evidence={"test": True},
                )

            h.agent.emit_result_message = _emit_and_complete  # type: ignore[method-assign]

            assert await h.agent.restore_active_polls() == 0
            assert h.removed == [oc_sid]
            assert [txt for txt, _ in h.results_emitted] == ["MERGED_REPLY"]
            with engine.connect() as conn:
                u1 = delivery_store.get_delivery(conn, "del_unres_mn_1")
                u2 = delivery_store.get_delivery(conn, "del_unres_mn_2")
            assert u1 is not None and u1["state"] == "accepted"
            assert u2 is not None and u2["state"] == "accepted"

    asyncio.run(_run())


def test_r3_claimed_accepted_start_cancel_marker_and_unwritten_v1_start_with_checkpoint(
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: (1) record_steer_inbox_cancellation / has_pending_inbox_cancellation
    persist and read cancellation intent even when an active Turn's initial delivery
    row is still 'claimed'. (2) An unwritten V1 start (0 post-baseline messages,
    empty /inbox) with a V1 checkpoint on a V2 replacement settles via missing_start
    instead of deferring indefinitely.

    Regression: (1) Filtering state=='accepted' only skipped claimed initial deliveries.
    (2) cross_version_v1_on_v2 blocked missing_start even when history was completely empty.
    Gap: Neither claimed-initial cancellation nor unwritten V1 start on V2 was covered.
    """
    from sqlalchemy import update
    from storage import message_deliveries as delivery_store
    from storage.models import agent_sessions

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id = "turn_r3_unw_v1_ckpt"

    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == session_id)
            .values(agent_name="opencode", agent_backend="opencode", workdir="/tmp/work")
        )
        init_del = delivery_store.insert_delivery(
            conn,
            delivery_id="del_init_uv1_1",
            session_id=session_id,
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id=session_id,
                platform="avibe",
                author="user",
                source="human",
                text="unwritten v1 start",
            ),
            dispatch_text="unwritten v1 start",
        )
        assert session_turns._claim_start_batch(
            conn,
            owner=SimpleNamespace(
                session_id=session_id,
                backend="opencode",
                session_anchor=session_id,
                workdir="/tmp/work",
                admitted=True,
                identity=None,
            ),
            turn_id=turn_id,
            session_id=session_id,
            backend="opencode",
            deliveries=[init_del],
            dispatch_text="unwritten v1 start",
        ) is not None
        t = delivery_store.get_turn(conn, turn_id)
        assert t is not None
        start_aid = str(t["start_attempt_id"])
        # Part 1: claimed initial delivery records and detects pending_delete cleanly.
        updated = delivery_store.record_steer_inbox_cancellation(
            conn,
            turn_id=turn_id,
            attempt_id=start_aid,
            disposition="pending_delete",
            inbox_id="msg_claimed_1",
        )
        assert len(updated) == 1
        assert delivery_store.has_pending_inbox_cancellation(
            conn, turn_id=turn_id, attempt_id=start_aid
        ) is True

    # Part 2: unwritten V1 start with V1 checkpoint on V2 replacement retires via missing_start.
    asyncio.run(
        session_turns.reconcile_start_attempt_not_written(
            turn_id, start_aid, backend="opencode"
        )
    )
    session_id_2 = session_id
    turn_id_2 = "turn_r3_unw_v1_ckpt_2"
    with engine.begin() as conn:
        init_del_2 = delivery_store.insert_delivery(
            conn,
            delivery_id="del_init_uv1_2",
            session_id=session_id_2,
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id=session_id_2,
                platform="avibe",
                author="user",
                source="human",
                text="unwritten v1 start 2",
            ),
            dispatch_text="unwritten v1 start 2",
        )
        assert session_turns._claim_start_batch(
            conn,
            owner=SimpleNamespace(
                session_id=session_id_2,
                backend="opencode",
                session_anchor=session_id_2,
                workdir="/tmp/work",
                admitted=True,
                identity=None,
            ),
            turn_id=turn_id_2,
            session_id=session_id_2,
            backend="opencode",
            deliveries=[init_del_2],
            dispatch_text="unwritten v1 start 2",
        ) is not None
        t2 = delivery_store.get_turn(conn, turn_id_2)
        assert t2 is not None
        start_aid_2 = str(t2["start_attempt_id"])

    async def _run() -> None:
        routes = [
            ("GET", "/api/session/oc_uv1_2/message", lambda _r: web.json_response({"data": [], "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", "/api/session/oc_uv1_2/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_v2_rep") as client:
            poll = _make_poll(
                opencode_session_id="oc_uv1_2",
                base_session_id=session_id_2,
                generation_id="ocg_dead_v1",
                attempt_id=start_aid_2,
                logical_turn_id=turn_id_2,
            )
            poll.processing_indicator["opencode_protocol"] = PROTOCOL_V1
            h = _build_restore_harness({"oc_uv1_2": poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            h.agent._restored_poll_continuity_checkpoint = lambda _p: {"protocol": PROTOCOL_V1}  # type: ignore[method-assign]
            assert await h.agent.restore_active_polls() == 0
            assert h.removed == ["oc_uv1_2"]

    asyncio.run(_run())


def test_r3_stalled_poll_read_does_not_hold_state_lock_and_v2_control_calls_bounded() -> None:
    """Contract: (1) _SteeringAwareOpenCodeServer.list_messages does not hold
    self._state.lock across list_session_messages / get_session_status I/O so Stop
    is never blocked behind a stalled poll read. (2) OpenCodeV2ServerClient applies
    bounded timeouts to /agent, /model, /api/session/active, /message, and /interrupt.

    Regression: Holding self._state.lock across unbounded poll reads froze Stop on
    handoff_state.lock, and /agent + /model had no timeout.
    Gap: No test verified lock release during stalled poll reads or bounded V2 timeouts.
    """
    from modules.agents.opencode.agent import (
        _OpenCodeSteerState,
        _SteeringAwareOpenCodeServer,
    )
    from modules.agents.opencode.v2_client import OpenCodeV2ServerClient

    async def _run() -> None:
        read_started = asyncio.Event()
        release_read = asyncio.Event()

        class _SlowServer:
            protocol = PROTOCOL_V2

            async def list_messages(self, _sid: str, _dir: str, **_kw: Any) -> list[dict[str, Any]]:
                read_started.set()
                await release_read.wait()
                return []

            async def get_session_status(self, _sid: str, _dir: str) -> dict[str, Any] | None:
                return None

        state = _OpenCodeSteerState(
            task=asyncio.current_task(),
            base_session_id="ses_lock",
            target_session_id="ses_lock",
            logical_turn_id="turn_lock",
            native_session_id="oc_lock",
            directory="/tmp",
            agent=None,
            model=None,
            reasoning_effort=None,
            system=None,
            baseline_message_ids=set(),
            generation=_SlowServer(),
        )
        wrapper = _SteeringAwareOpenCodeServer(state.generation, state)
        poll_task = asyncio.create_task(wrapper.list_messages("oc_lock", "/tmp"))
        await read_started.wait()
        # state.lock MUST be immediately acquirable while list_messages is stalled.
        await asyncio.wait_for(state.lock.acquire(), timeout=0.1)
        state.lock.release()
        release_read.set()
        await poll_task

        # Verify V2 client passes bounded timeouts on /agent, /model, /active, /interrupt.
        seen_timeouts: list[tuple[str, float | None]] = []
        client = OpenCodeV2ServerClient("http://127.0.0.1:1", auth_secret="test-secret")
        client._plugin_ready_dir = None

        async def _fake_req(method: str, path: str, **kw: Any) -> Any:
            to = kw.get("timeout")
            seen_timeouts.append((path, getattr(to, "total", None) if to is not None else None))
            if kw.get("return_status"):
                return 200, {"data": {}}
            return {"data": {}}

        client._request_json = _fake_req  # type: ignore[method-assign]
        try:
            await client._prepare_turn_controls(
                "s1", "/tmp", agent="a1", model={"providerID": "p", "modelID": "m"}, reasoning_effort=None, system=None
            )
            await client.get_session_status("s1", "/tmp")
            await client.abort_session("s1", "/tmp")
        finally:
            await client.close_http_session()

        assert len(seen_timeouts) == 4
        for path, total in seen_timeouts:
            assert total is not None and 0 < total <= 30, f"unbounded timeout on {path}: {total}"

    asyncio.run(_run())


def test_r3_steering_publication_fenced_against_inflight_stop_prevents_racing_steer() -> None:
    """Contract: Real _run_turn publication of _steering_states is fenced by
    _PromptDispatchFence.lock against an in-flight handle_stop / abort_session:
    - While abort_session is in flight right after prompt_async returns, _run_turn
      cannot publish _steering_states and a racing steer_active_turn cannot submit.
    - When abort_session returns True, Stop succeeds and _steering_states is never
      published.
    - When abort_session returns False, Stop refuses and _run_turn proceeds to
      publish _steering_states and enter the poll loop normally.

    Regression: Publishing _steering_states without acquiring dispatch_fence.lock
    allowed _run_turn to expose the steering owner during abort_session and let a
    racing steer submit across the interrupt.
    Gap: Prior test mocked publication instead of exercising real _run_turn.
    """
    import threading
    from core.services.agent_steering import (
        ActiveSteerTarget,
        SteerOutcome,
        SteerRequest,
    )
    from tests.test_opencode_stop_receipt import (
        _BlockingPollLoop,
        _StubOpenCodeServer,
        _process_message_agent,
        _process_message_request,
    )

    async def _run() -> None:
        for abort_ok in (True, False):
            server = _StubOpenCodeServer()
            poll_loop = _BlockingPollLoop()
            agent = _process_message_agent(server, poll_loop)
            loop = asyncio.get_running_loop()

            after_prompt = asyncio.Event()
            release_after_prompt = threading.Event()
            abort_entered = asyncio.Event()
            release_abort = asyncio.Event()
            steer_submitted: list[str] = []

            def _blocking_update_active_poll_state(*_args: Any, **_kwargs: Any) -> None:
                loop.call_soon_threadsafe(after_prompt.set)
                release_after_prompt.wait(timeout=5)

            agent.sessions.update_active_poll_state = _blocking_update_active_poll_state

            async def _blocking_abort(sid: str, directory: str) -> bool:
                server.aborted.append((sid, directory))
                abort_entered.set()
                await release_abort.wait()
                return abort_ok

            async def _record_steer_prompt(*args: Any, **kwargs: Any) -> None:
                if kwargs.get("is_steer"):
                    steer_submitted.append(str(kwargs.get("text") or ""))
                await _StubOpenCodeServer.prompt_async(server, *args, **kwargs)

            server.abort_session = _blocking_abort  # type: ignore[method-assign]
            server.prompt_async = _record_steer_prompt  # type: ignore[method-assign]

            msg_req = _process_message_request()
            msg_task = asyncio.create_task(agent.handle_message(msg_req))
            await asyncio.wait_for(after_prompt.wait(), timeout=5)

            stop_req = _process_message_request()
            stop_task = asyncio.create_task(agent.handle_stop(stop_req))
            await asyncio.wait_for(abort_entered.wait(), timeout=5)

            # Release _run_turn so it hits real _steering_states publication while abort is in flight.
            base_sid = msg_req.base_session_id
            release_after_prompt.set()
            await asyncio.sleep(0.05)
            assert base_sid not in agent._steering_states
            steer_res = await agent.steer_active_turn(
                SteerRequest(
                    target_session_id=base_sid,
                    expected_logical_turn_id="turn_1",
                    expected_native_turn_id=f"opencode:oc-session:{getattr(server, 'generation_id', 'gen')}",
                    text="racing steer",
                    attempt_id="atm_" + ("ee" * 16),
                ),
                ActiveSteerTarget(
                    runtime_key=base_sid,
                    logical_turn_id="turn_1",
                    context=msg_req.context,
                    agent_request=msg_req,
                    agent=agent,
                ),
            )
            assert steer_res.outcome is SteerOutcome.NOT_ACTIVE
            assert steer_submitted == []

            release_abort.set()
            stopped = await stop_task
            if abort_ok:
                assert stopped is True
                assert base_sid not in agent._steering_states
                await asyncio.wait_for(msg_task, timeout=5)
            else:
                assert stopped is False
                assert stop_req.stop_failure_reason == "refused"
                await asyncio.wait_for(poll_loop.entered.wait(), timeout=5)
                assert base_sid in agent._steering_states
                msg_task.cancel()
                try:
                    await asyncio.wait_for(msg_task, timeout=5)
                except asyncio.CancelledError:
                    pass

    asyncio.run(_run())


def test_r3_migrated_v1_to_v2_correlates_start_and_merged_steer_with_attachments_and_rejects_mismatch(
    managers,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recover attachment batches by identity and leave an unattributed attachment unresolved."""
    from sqlalchemy import update
    from core.workbench_media import file_attachments_from_specs, resolve_attachment_specs
    from modules.agents.base import AgentInputMetadata, message_with_files
    from storage import media_service
    from storage import message_deliveries as delivery_store
    from storage.models import agent_sessions

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"

    f_start = tmp_path / "start.png"
    f_steer_a = tmp_path / "steer_a.png"
    f_steer_b = tmp_path / "steer_b.png"
    f_start.write_bytes(b"png-start")
    f_steer_a.write_bytes(b"png-steer-a")
    f_steer_b.write_bytes(b"png-steer-b")

    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == session_id)
            .values(agent_name="opencode", agent_backend="opencode", workdir=str(tmp_path))
        )
        tok_start = media_service.register(
            conn,
            scope_id=None,
            session_id=session_id,
            kind="image",
            source="user_upload",
            local_path=str(f_start),
            file_name="start.png",
            content_type="image/png",
        )
        tok_steer_a = media_service.register(
            conn,
            scope_id=None,
            session_id=session_id,
            kind="image",
            source="user_upload",
            local_path=str(f_steer_a),
            file_name="steer_a.png",
            content_type="image/png",
        )
        tok_steer_b = media_service.register(
            conn,
            scope_id=None,
            session_id=session_id,
            kind="image",
            source="user_upload",
            local_path=str(f_steer_b),
            file_name="steer_b.png",
            content_type="image/png",
        )
        start_files = tuple(
            file_attachments_from_specs(
                resolve_attachment_specs(conn, session_id=session_id, attachments=[{"token": tok_start}])
            )
            or ()
        )
        steer_ab_files = tuple(
            file_attachments_from_specs(
                resolve_attachment_specs(
                    conn,
                    session_id=session_id,
                    attachments=[{"token": tok_steer_a}, {"token": tok_steer_b}],
                )
            )
            or ()
        )
        steer_a_files = tuple(
            file_attachments_from_specs(
                resolve_attachment_specs(conn, session_id=session_id, attachments=[{"token": tok_steer_a}])
            )
            or ()
        )

    # Case 1: Start with attachment + merged 2-delivery steer with attachments -> exact match & settle.
    turn_id_1 = "turn_r3_attach_ok"
    oc_sid_1 = "oc_r3_attach_ok"
    steer_aid_1 = "atm_" + ("91" * 16)
    with engine.begin() as conn:
        init_del_1 = delivery_store.insert_delivery(
            conn,
            delivery_id="del_init_att_1",
            session_id=session_id,
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id=session_id,
                platform="avibe",
                author="user",
                source="human",
                text="check this",
                content={"attachments": [{"token": tok_start}]},
            ),
            dispatch_text="check this",
        )
        assert session_turns._claim_start_batch(
            conn,
            owner=SimpleNamespace(
                session_id=session_id,
                backend="opencode",
                session_anchor=session_id,
                workdir=str(tmp_path),
                admitted=True,
                identity=None,
            ),
            turn_id=turn_id_1,
            session_id=session_id,
            backend="opencode",
            deliveries=[init_del_1],
            dispatch_text="check this",
        ) is not None
        t1 = delivery_store.get_turn(conn, turn_id_1)
        assert t1 is not None
        start_aid_1 = str(t1["start_attempt_id"])
        for did, body, tok in (
            ("del_steer_att_1a", "part one", tok_steer_a),
            ("del_steer_att_1b", "part two", tok_steer_b),
        ):
            delivery_store.insert_delivery(
                conn,
                delivery_id=did,
                session_id=session_id,
                priority="p3",
                state="reconciling_steer",
                snapshot=delivery_store.message_snapshot(
                    scope_id=None,
                    session_id=session_id,
                    platform="avibe",
                    author="user",
                    source="human",
                    text=body,
                    content={"attachments": [{"token": tok}]},
                ),
                dispatch_text=body,
                current_attempt_id=steer_aid_1,
                current_attempt_kind="steer",
                current_target_turn_id=turn_id_1,
                current_expected_native_turn_id=f"opencode:{oc_sid_1}:ocg_dead_v1_att_1",
            )

    cfg = SimpleNamespace(include_time_info=True, include_user_info=False)
    meta = AgentInputMetadata(workbench_owner=True)
    rendered_start = meta.render(message_with_files("check this", start_files), cfg)
    rendered_merged_steer = meta.render(message_with_files("part one\npart two", steer_ab_files), cfg)
    _legacy_attempts(monkeypatch, tmp_path, oc_sid_1, {
        start_aid_1: "msg_att_init_1", steer_aid_1: "msg_att_steer_1",
    })
    rows_ok_desc = [
        {
            "id": "msg_att_asst_1",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 2005, "completed": 2006},
            "content": [{"type": "text", "text": "ATTACH_REPLY"}],
        },
        {"id": "msg_att_steer_1", "type": "user", "time": {"created": 2002}, "text": rendered_merged_steer},
        {"id": "msg_att_init_1", "type": "user", "time": {"created": 2000}, "text": rendered_start},
    ]

    async def _run() -> None:
        routes_1 = [
            ("GET", f"/api/session/{oc_sid_1}/message", lambda _r: web.json_response({"data": rows_ok_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", f"/api/session/{oc_sid_1}/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes_1, generation_id="ocg_v2_att_1") as client1:
            poll1 = _make_poll(
                opencode_session_id=oc_sid_1,
                base_session_id=session_id,
                generation_id="ocg_dead_v1_att_1",
                attempt_id=start_aid_1,
                logical_turn_id=turn_id_1,
            )
            poll1.processing_indicator["opencode_protocol"] = PROTOCOL_V1
            h1 = _build_restore_harness({oc_sid_1: poll1}, client1, monkeypatch)
            h1.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )

            async def _emit_and_complete(_ctx, txt, **kw):
                h1.results_emitted.append((txt, kw))
                session_turns._terminalize_durable_turn(
                    turn_id_1,
                    "completed",
                    settled_by="terminal_result",
                    evidence_kind="terminal_result",
                    evidence={"test": True},
                )

            h1.agent.emit_result_message = _emit_and_complete  # type: ignore[method-assign]

            assert await h1.agent.restore_active_polls() == 0
            assert h1.removed == [oc_sid_1]
            assert [txt for txt, _ in h1.results_emitted] == ["ATTACH_REPLY"]
            assert h1.failures_emitted == []
            with engine.connect() as conn:
                i1 = delivery_store.get_delivery(conn, "del_init_att_1")
                s1a = delivery_store.get_delivery(conn, "del_steer_att_1a")
                s1b = delivery_store.get_delivery(conn, "del_steer_att_1b")
            assert i1 is not None and i1["state"] == "accepted"
            assert s1a is not None and s1a["state"] == "accepted"
            assert s1b is not None and s1b["state"] == "accepted"

        # Case 2: Same body text but differing attachment -> must NOT falsely match (stays UNKNOWN).
        turn_id_2 = "turn_r3_attach_mismatch"
        oc_sid_2 = "oc_r3_attach_mismatch"
        steer_aid_2 = "atm_" + ("92" * 16)
        with engine.begin() as conn:
            init_del_2 = delivery_store.insert_delivery(
                conn,
                delivery_id="del_init_att_2",
                session_id=session_id,
                priority="p3",
                state="queued",
                snapshot=delivery_store.message_snapshot(
                    scope_id=None,
                    session_id=session_id,
                    platform="avibe",
                    author="user",
                    source="human",
                    text="start plain",
                ),
                dispatch_text="start plain",
            )
            assert session_turns._claim_start_batch(
                conn,
                owner=SimpleNamespace(
                    session_id=session_id,
                    backend="opencode",
                    session_anchor=session_id,
                    workdir=str(tmp_path),
                    admitted=True,
                    identity=None,
                ),
                turn_id=turn_id_2,
                session_id=session_id,
                backend="opencode",
                deliveries=[init_del_2],
                dispatch_text="start plain",
            ) is not None
            t2 = delivery_store.get_turn(conn, turn_id_2)
            assert t2 is not None
            start_aid_2 = str(t2["start_attempt_id"])
            # Pending steer carries steer_b.png, while history only has steer_a.png with same body!
            delivery_store.insert_delivery(
                conn,
                delivery_id="del_steer_att_2",
                session_id=session_id,
                priority="p3",
                state="reconciling_steer",
                snapshot=delivery_store.message_snapshot(
                    scope_id=None,
                    session_id=session_id,
                    platform="avibe",
                    author="user",
                    source="human",
                    text="same caption",
                    content={"attachments": [{"token": tok_steer_b}]},
                ),
                dispatch_text="same caption",
                current_attempt_id=steer_aid_2,
                current_attempt_kind="steer",
                current_target_turn_id=turn_id_2,
                current_expected_native_turn_id=f"opencode:{oc_sid_2}:ocg_dead_v1_att_2",
            )

        _legacy_attempts(monkeypatch, tmp_path, oc_sid_2, {start_aid_2: "msg_att_init_2"})
        rows_mismatch_desc = [
            {
                "id": "msg_att_asst_2",
                "type": "assistant",
                "finish": "stop",
                "time": {"created": 2005, "completed": 2006},
                "content": [{"type": "text", "text": "WRONG_ATTACHMENT_REPLY"}],
            },
            {
                "id": "msg_att_steer_2_other",
                "type": "user",
                "time": {"created": 2002},
                "text": message_with_files("same caption", steer_a_files),
            },
            {"id": "msg_att_init_2", "type": "user", "time": {"created": 2000}, "text": "start plain"},
        ]
        routes_2 = [
            ("GET", f"/api/session/{oc_sid_2}/message", lambda _r: web.json_response({"data": rows_mismatch_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", f"/api/session/{oc_sid_2}/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes_2, generation_id="ocg_v2_att_2") as client2:
            poll2 = _make_poll(
                opencode_session_id=oc_sid_2,
                base_session_id=session_id,
                generation_id="ocg_dead_v1_att_2",
                attempt_id=start_aid_2,
                logical_turn_id=turn_id_2,
            )
            poll2.processing_indicator["opencode_protocol"] = PROTOCOL_V1
            h2 = _build_restore_harness({oc_sid_2: poll2}, client2, monkeypatch)
            h2.agent.controller.session_turns = session_turns
            assert await h2.agent._reconcile_readonly_start_acceptance(
                poll2,
                logical_turn_id=turn_id_2,
                start_attempt_id=start_aid_2,
                start_attempt_found=True,
            )
            assert await h2.agent.restore_active_polls() == 0
            # Differing attachment MUST NOT falsely match or replay or complete.
            assert h2.removed == [oc_sid_2]
            assert len(h2.failures_emitted) == 1
            assert h2.results_emitted == []
            with engine.connect() as conn:
                s2 = delivery_store.get_delivery(conn, "del_steer_att_2")
            assert s2 is not None and s2["state"] == "retired" and "unknown" in s2["delivery_history_json"]

    asyncio.run(_run())


def test_r3_stop_revalidates_poll_ownership_and_preserves_successor_poll() -> None:
    """Contract: Because handle_stop releases session_lock across native abort and
    task cancellation, reacquiring session_lock MUST revalidate that no successor
    took over the base session and that any persisted active poll still belongs to
    the stopped turn before calling _retire_active_poll (mark_run_inactive + delete).

    Regression: handle_stop only checked `_active_poll_is_persisted(oc_sid)`, so a
    successor that reused the same native session during the abort wait had its
    newly persisted poll deleted and run marker cleared by the finishing Stop.
    Gap: No test raced a successor reusing the native session against handle_stop.
    """
    from tests.test_opencode_stop_receipt import (
        _BlockingPollLoop,
        _StubOpenCodeServer,
        _process_message_agent,
        _process_message_request,
    )

    async def _run() -> None:
        for case in (
            "successor_active",
            "successor_poll_replaced",
            "successor_poll_replaced_lookup_error",
            "stopped_turn_normal_cleanup",
            "stopped_turn_still_owned",
        ):
            server = _StubOpenCodeServer()
            server.protocol = PROTOCOL_V2
            poll_loop = _BlockingPollLoop()
            agent = _process_message_agent(server, poll_loop)

            oc_sid = "oc-session"
            base_sid = "base_stop_race"
            stopped_poll = _make_poll(
                opencode_session_id=oc_sid,
                base_session_id=base_sid,
                generation_id=getattr(server, "generation_id", "gen"),
                attempt_id="atm_" + ("11" * 16),
                logical_turn_id="turn_old",
            )
            successor_poll = _make_poll(
                opencode_session_id=oc_sid,
                base_session_id=base_sid,
                generation_id=getattr(server, "generation_id", "gen"),
                attempt_id="atm_" + ("22" * 16),
                logical_turn_id="turn_successor",
            )
            successor_poll.started_at = stopped_poll.started_at + 5.0

            stored_polls: dict[str, Any] = {oc_sid: stopped_poll}
            removed_polls: list[str] = []
            inactive_calls: list[str] = []
            continuity_calls: list[str] = []
            get_poll_calls = 0

            def _get_poll(sid: str) -> Any:
                nonlocal get_poll_calls
                get_poll_calls += 1
                if case == "successor_poll_replaced_lookup_error" and get_poll_calls >= 2:
                    raise RuntimeError("transient sqlite lock")
                return stored_polls.get(sid)

            agent.sessions.get_active_poll = _get_poll
            agent.sessions.remove_active_poll = lambda sid: (removed_polls.append(sid), stored_polls.pop(sid, None))

            async def _capture_continuity(**kw: Any) -> None:
                continuity_calls.append(str(kw.get("native_session_id") or ""))

            agent._capture_stopped_turn_continuity_evidence = _capture_continuity  # type: ignore[method-assign]

            async def _mark_inactive(sid: str) -> None:
                inactive_calls.append(sid)

            server.mark_run_inactive = _mark_inactive  # type: ignore[method-assign]

            old_task = asyncio.create_task(asyncio.sleep(60))
            agent._active_requests[base_sid] = old_task
            agent._session_manager.set_request_session(base_sid, oc_sid, "/tmp", "key")
            agent._session_generations[base_sid] = server

            successor_task: asyncio.Task[Any] | None = None

            async def _abort_with_race(sid: str, directory: str) -> bool:
                nonlocal successor_task
                if case == "successor_active":
                    successor_task = asyncio.create_task(asyncio.sleep(60))
                    agent._active_requests[base_sid] = successor_task
                    stored_polls[oc_sid] = successor_poll
                elif case in {"successor_poll_replaced", "successor_poll_replaced_lookup_error"}:
                    # Even if _active_requests was popped, the persisted poll now belongs to successor.
                    agent._active_requests.pop(base_sid, None)
                    stored_polls[oc_sid] = successor_poll
                elif case == "stopped_turn_normal_cleanup":
                    # Normal cancelled task retired its own poll before Stop reacquired lock.
                    stored_polls.pop(oc_sid, None)
                return True

            server.abort_session = _abort_with_race  # type: ignore[method-assign]

            stop_req = _process_message_request()
            stop_req.base_session_id = base_sid
            stop_req.context.platform_specific["turn_token"] = "turn_old"
            try:
                assert await agent.handle_stop(stop_req) is True
                if case in {"successor_active", "successor_poll_replaced", "successor_poll_replaced_lookup_error"}:
                    assert inactive_calls == [], f"{case}: Stop cleared successor run marker!"
                    assert removed_polls == [], f"{case}: Stop deleted successor poll!"
                    assert continuity_calls == [], f"{case}: Stop overwrote successor continuity!"
                    assert stored_polls.get(oc_sid) is successor_poll
                elif case == "stopped_turn_normal_cleanup":
                    assert continuity_calls == [oc_sid]
                    assert inactive_calls == []
                    assert removed_polls == []
                else:
                    assert continuity_calls == [oc_sid]
                    assert inactive_calls == [oc_sid]
                    assert removed_polls == [oc_sid]
                    assert oc_sid not in stored_polls
            finally:
                if successor_task is not None and not successor_task.done():
                    successor_task.cancel()
                    try:
                        await successor_task
                    except asyncio.CancelledError:
                        pass

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("protocol", "steer_mode"),
    [(protocol, mode) for protocol in (PROTOCOL_V1, PROTOCOL_V2)
     for mode in ("timed_out_ack", "accepted_steer", "late_publish", "second_idle", "busy_again", "unwritten", "retry_error", "final_error")]
    + [(PROTOCOL_V2, "inbox"), (PROTOCOL_V2, "inbox_error"), (PROTOCOL_V2, "inbox_recovers"), (PROTOCOL_V2, "consuming")],
)
def test_r4_stale_idle_snapshot_discarded_after_concurrent_steer_both_ack_and_timeout(
    protocol: str,
    steer_mode: str,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """Contract: When _SteeringAwareOpenCodeServer.list_messages fetches [start, old_answer]
    and idle status outside state.lock while a concurrent steer_active_turn arms a
    follow-up (either accepted or timed-out ACK), re-acquiring state.lock MUST detect
    the changed steer epoch, discard the stale idle snapshot without holding state.lock
    across network I/O, and re-fetch so the follow-up's reply is delivered instead of
    the old answer.

    Regression: list_messages only re-fetched when `not status_fetched`; because
    final_snapshot was already True, status_fetched was True and the stale idle
    snapshot was applied, returning old_answer and closing the poll.
    Gap: No existing test raced an already-fetched idle snapshot against steer_active_turn.
    """
    from core.services.agent_steering import ActiveSteerTarget, SteerOutcome, SteerRequest
    from modules.agents.opencode.agent import (
        OpenCodeAgent,
        _OpenCodeSteerState,
        _SteeringAwareOpenCodeServer,
    )
    from modules.agents.opencode.v2_client import OpenCodeV2ServerClient

    if steer_mode == "inbox_error":
        from storage import message_deliveries as delivery_store

        turns, _, engine, _, starts = request.getfixturevalue("managers")
        _seed_durable_turn_with_steer(
            turns, engine, session_id="ses_fsm", turn_id="turn_r4_1", oc_sid="oc_r4_stale_idle",
            init_delivery_id="init", steer_delivery_id="follow", steer_attempt_id="atm_" + "ab" * 16,
            steer_text="follow up",
        )

    async def _run() -> None:
        base_sid = "ses_fsm"
        oc_sid = "oc_r4_stale_idle"
        old_messages = [
            {"info": {"id": "msg_u1", "role": "user"}, "parts": [{"type": "text", "text": "start"}]},
            {
                "info": {"id": "msg_a1", "role": "assistant", "finish": "stop", "time": {"completed": 100}},
                "parts": [{"type": "text", "text": "OLD_ANSWER"}],
            },
        ]
        new_messages = [
            *old_messages,
            {"info": {"id": "msg_u2", "role": "user"}, "parts": [{"type": "text", "text": "follow up"}]},
            {
                "info": {"id": "msg_a2", "role": "assistant", "finish": "stop", "time": {"completed": 200}},
                "parts": [{"type": "text", "text": "NEW_ANSWER"}],
            },
        ]

        status_entered = asyncio.Event()
        release_stale_status = asyncio.Event()
        steer_written = False
        list_calls = 0
        prompt_calls = 0
        published = False
        inbox_reads = 0
        post_write_status_reads = 0

        class _RaceServer:
            def __init__(self) -> None:
                self.protocol = protocol
                self.generation_id = "ocg_r4_race"

            async def list_messages(self, _sid: str, _dir: str, **_kw: Any) -> list[dict[str, Any]]:
                nonlocal list_calls
                list_calls += 1
                # Ensure poll loop's network I/O never holds state.lock.
                if asyncio.current_task() is poll_task:
                    assert not state.lock.locked(), "poll list_messages held state.lock"
                if steer_mode in {"retry_error", "final_error"} and post_write_status_reads >= 2 and not published:
                    return [*new_messages[:-1], {
                        "info": {"id": "err", "role": "assistant", "error": {"name": "RateLimit"},
                                 "time": {"completed": 150}}, "parts": [],
                    }]
                return list(new_messages) if published else list(old_messages)

            async def find_pending_attempt(self, sid, directory, attempt):
                nonlocal inbox_reads
                assert not state.lock.locked()
                assert attempt == "atm_" + "ab" * 16
                inbox_reads += 1
                if steer_mode == "inbox_error" or (steer_mode == "inbox_recovers" and inbox_reads < 3):
                    raise TimeoutError("inbox unavailable")
                if steer_mode in {"inbox", "inbox_recovers"}:
                    return "msg_pending"
                return None

            async def get_session_status(self, _sid: str, _dir: str) -> dict[str, Any] | None:
                nonlocal published, post_write_status_reads
                if asyncio.current_task() is poll_task:
                    assert not state.lock.locked()
                if steer_written:
                    post_write_status_reads += 1
                if steer_mode == "retry_error" and post_write_status_reads == 3:
                    published = True
                    return {"type": "retry"}
                if steer_mode == "busy_again" and post_write_status_reads == 2:
                    # The follow-up has started, but history still ends in the primary reply.
                    return {"type": "busy"}
                if steer_mode == "busy_again" and post_write_status_reads == 3:
                    published = True
                if steer_written and steer_mode == "second_idle" and post_write_status_reads == 2:
                    published = True
                if steer_written and steer_mode == "late_publish":
                    published = True  # The history read has already returned the old answer.
                if steer_mode == "inbox_recovers" and inbox_reads >= 3:
                    published = True
                if steer_written and steer_mode in {"inbox", "consuming"} and inbox_reads:
                    published = True
                    return {"type": "busy"}
                if not steer_written and not status_entered.is_set():
                    if asyncio.current_task() is poll_task:
                        assert not state.lock.locked(), "poll get_session_status held state.lock"
                    status_entered.set()
                    await release_stale_status.wait()
                    return None  # Stale idle snapshot from before steer!
                return None

            async def prompt_async(self, *_args: Any, **_kwargs: Any) -> None:
                nonlocal steer_written, prompt_calls, published
                prompt_calls += 1
                published = steer_mode in {"timed_out_ack", "accepted_steer"}
                steer_written = True
                if steer_mode != "accepted_steer":
                    raise asyncio.TimeoutError("ack timed out after server accepted")

        server = _RaceServer()
        if protocol == PROTOCOL_V2:
            # Make isinstance(server, OpenCodeV2ServerClient) check harmless without real HTTP.
            assert not isinstance(server, OpenCodeV2ServerClient)

        agent = OpenCodeAgent.__new__(OpenCodeAgent)
        agent.name = "opencode"
        agent.controller = SimpleNamespace(config=SimpleNamespace(include_time_info=False, include_user_info=False))
        state = _OpenCodeSteerState(
            task=asyncio.current_task(),
            base_session_id=base_sid,
            target_session_id=base_sid,
            logical_turn_id="turn_r4_1",
            native_session_id=oc_sid,
            directory="/tmp",
            agent=None,
            model=None,
            reasoning_effort=None,
            system=None,
            baseline_message_ids=set(),
            generation=server,
        )
        agent._steering_states = {base_sid: state}
        agent._active_requests = {base_sid: state.task}
        agent._session_manager = SimpleNamespace(
            get_request_session=lambda _sid: (oc_sid, "/tmp", "key"),
            get_session_lock=lambda _sid: asyncio.Lock(),
        )
        wrapper = _SteeringAwareOpenCodeServer(server, state)

        if steer_mode in {"retry_error", "final_error", "inbox_error"}:
            poll = _make_poll(opencode_session_id=oc_sid, base_session_id=base_sid,
                              working_path="/tmp", logical_turn_id="turn_r4_1")
            h = _build_restore_harness({oc_sid: poll}, server, monkeypatch)
            if steer_mode == "retry_error":
                # A successful follow-up also delivers the earlier, superseded reply.
                async def delivered(_controller, _ctx, output):
                    h.outputs_emitted.append(output)
                    return SimpleNamespace(delivered=True)
                monkeypatch.setattr(poll_loop_mod, "emit_output", delivered)
            if steer_mode == "inbox_error":
                h.agent.controller.session_turns = turns
                turns.controller._session_id_from_context = lambda _ctx: base_sid
                assert await h.agent._reconcile_readonly_start_acceptance(
                    poll, logical_turn_id="turn_r4_1", start_attempt_id=ATTEMPT_ID, start_attempt_found=True,
                )
            poll_task = asyncio.create_task(h.agent._poll_loop.run_restored_poll_loop(poll, wrapper))
        else:
            poll_task = asyncio.create_task(wrapper.list_messages(oc_sid, "/tmp"))
        await asyncio.wait_for(status_entered.wait(), timeout=2.0)

        # Concurrent steer arrives while poll's get_session_status is in flight.
        # Simulate pre-write busy status for steer_active_turn's own check.
        orig_status = server.get_session_status

        async def _steer_status(sid: str, directory: str) -> dict[str, Any] | None:
            if not steer_written:
                return {"type": "busy"}
            return await orig_status(sid, directory)

        server.get_session_status = _steer_status  # type: ignore[method-assign]
        steer_res = await agent.steer_active_turn(
            SteerRequest(
                target_session_id=base_sid,
                expected_logical_turn_id="turn_r4_1",
                expected_native_turn_id=state.native_turn_id,
                text="follow up",
                attempt_id="atm_" + ("ab" * 16),
            ),
            ActiveSteerTarget(
                runtime_key=base_sid,
                logical_turn_id="turn_r4_1",
                context=SimpleNamespace(platform_specific={}),
                agent_request=SimpleNamespace(base_session_id=base_sid),
                agent=agent,
            ),
        )
        if steer_mode != "accepted_steer":
            assert steer_res.outcome is SteerOutcome.UNKNOWN
            assert state.awaiting_prompt_accepted is False
            if steer_mode == "inbox_error":
                await turns._finish_steer("follow", steer_res, context=None)
        else:
            assert state.awaiting_prompt_accepted is True

        # Now release the stale idle status from the pre-steer poll read.
        server.get_session_status = orig_status  # type: ignore[method-assign]
        release_stale_status.set()
        result_messages = await asyncio.wait_for(poll_task, timeout=2.0)
        assert prompt_calls == 1
        if steer_mode in {"retry_error", "final_error"}:
            if steer_mode == "retry_error":
                assert [text for text, _ in h.results_emitted] == ["NEW_ANSWER"]
                assert not h.failures_emitted
            else:
                assert len(h.failures_emitted) == 1 and not h.results_emitted
            return
        if steer_mode == "unwritten":
            assert result_messages[-1]["info"]["id"] == "msg_a1"
            assert state.closing
            return
        if steer_mode == "inbox_error":
            assert [text for text, _ in h.results_emitted] == ["OLD_ANSWER"]
            assert not h.failures_emitted
            assert inbox_reads == 3
            assert not state.awaiting_prompt_accepted
            turns._terminalize_durable_turn(
                "turn_r4_1", "completed", settled_by="terminal_result",
                evidence_kind="terminal_result", evidence={"test": True},
            )
            with engine.connect() as conn:
                assert delivery_store.get_turn(conn, "turn_r4_1")["state"] == "terminal"
                row = delivery_store.get_delivery(conn, "follow")
                assert row["state"] == "reconciling_steer"
                assert row["current_receipt_outcome"] == "unknown"
                assert row["current_attempt_id"] == "atm_" + "ab" * 16
            assert not starts
            # Restoration has released the runtime target. Exercise the production dispatcher.
            agent._session_generations = {base_sid: server}
            agent.sessions = h.sessions
            agent._steering_states.clear()
            turns.controller.agent_service = SimpleNamespace(agents={"opencode": agent}, _turn_gates={})
            server.find_pending_attempt = AsyncMock(return_value="msg_pending")
            await turns._recover_steer_attempts(base_sid, terminal_only=True)
            with engine.connect() as conn:
                assert delivery_store.get_delivery(conn, "follow")["state"] == "accepted"
            assert prompt_calls == 1
            return
        assert result_messages[-1]["info"]["id"] == "msg_a2", (
            f"Stale old answer returned instead of follow-up reply: {result_messages[-1]}"
        )
        assert list_calls >= 2

    asyncio.run(_run())


@pytest.mark.parametrize("evidence", ["late", "paged", "unavailable", "successor", "offline", "send_failure"])
def test_terminal_opencode_steer_recovers_without_live_gate(managers, monkeypatch, tmp_path, evidence):
    """A lost human receipt after ordinary completion must not fence the next queued message.
    The live poll test retains its request session, which a controller restart loses.
    """
    from core.services.agent_steering import SteerOutcome, result
    from storage import message_deliveries as store

    turns, restarted, engine, fresh, starts = managers
    attachments = _notes_attachment(engine, tmp_path)
    sid, native, turn = "ses_fsm", "oc_prior", "turn_prior"
    _seed_durable_turn_with_steer(
        turns, engine, session_id=sid, turn_id=turn, oc_sid=native, init_delivery_id="initial",
        steer_delivery_id="follow", steer_attempt_id=ATTEMPT_ID, steer_text="same", attachments=attachments,
    )

    async def run():
        if evidence == "paged":
            # A full usable newest page hides an exact receipt after the poll is gone.
            cursors = []

            async def history(req):
                cursor = req.query.get("cursor")
                cursors.append(cursor)
                if not cursor:
                    rows = [{"id": f"answer_{n}", "type": "assistant"} for n in range(200)]
                    return web.json_response({"data": rows, "cursor": {"next": "older"}})
                return web.json_response({"data": [{"id": ATTEMPT_MSG_ID, "type": "user"}],
                                          "cursor": {"next": "unrelated"}})

            routes = [
                ("GET", f"/api/session/{native}/inbox", lambda _: web.json_response({"data": []})),
                ("GET", f"/api/session/{native}/message", history),
            ]
            async with _loopback_v2_client(routes, generation_id="new") as client:
                await recover(client)
            assert cursors == [None, "older"]
            return
        server = SimpleNamespace(protocol=PROTOCOL_V1, generation_id="new", active_run_sessions=set())
        server.list_messages = AsyncMock(return_value=[
            {"info": {"id": ATTEMPT_MSG_ID, "role": "user"}, "parts": []},
        ])
        if evidence in {"unavailable", "offline", "send_failure"}:
            server.list_messages.side_effect = TimeoutError()
        await recover(server)

    async def recover(server):
        accepted = evidence in {"late", "paged"}
        h = _build_restore_harness({}, server, monkeypatch)
        agent = h.agent
        agent.controller.session_turns = turns
        turns.controller._session_id_from_context = lambda _ctx: sid
        assert await agent._reconcile_readonly_start_acceptance(
            _make_poll(opencode_session_id=native, base_session_id=sid, logical_turn_id=turn),
            logical_turn_id=turn, start_attempt_id="atm_" + "c" * 32, start_attempt_found=True,
        )
        await turns._finish_steer("follow", result(SteerOutcome.UNKNOWN, reason="lost_ack"), context=None)
        turns._terminalize_durable_turn(
            turn, "completed", settled_by="terminal_result", evidence_kind="terminal_result",
            evidence={"result_text": "original"},
        )
        with engine.begin() as conn:
            store.insert_delivery(
                conn, delivery_id="later", session_id=sid, priority="p3", state="queued",
                snapshot=store.message_snapshot(scope_id=None, session_id=sid, platform="avibe",
                                                author="user", source="user", text="later"),
                dispatch_text="later",
            )
            assert store.ordering_head(conn, sid)["id"] == "follow"
        agent._runtime = SimpleNamespace(current=lambda: server)
        agent._session_manager.get_request_session = lambda _sid: None
        agent.sessions.get_agent_session_by_id = lambda _sid: {
            "native_session_id": "oc_other" if evidence == "successor" else native,
            "agent_backend": "opencode", "workdir": "/tmp/work",
        }
        restarted.controller.agent_service = SimpleNamespace(agents={"opencode": agent}, _turn_gates={})
        notify = restarted.controller.emit_agent_message = AsyncMock(return_value="notice")
        # A retired input no longer participates in recovery scans. The notice
        # must still reach a reconnecting transport or retry a failed send.
        if evidence == "offline":
            restarted.controller.is_im_transport_ready = lambda platform: False
        if evidence == "send_failure":
            restarted.LOST_TURN_RETRY_DELAYS = (0.0,)
            notify.side_effect = [None, "notice"]
        from sqlalchemy import update
        from storage.models import session_turns
        if not accepted:
            await restarted._recover_steer_attempts(sid, service_restart=True)
            notify.assert_not_awaited()
        with engine.begin() as conn:
            conn.execute(update(session_turns).where(session_turns.c.id == turn).values(
                terminal_at="2020-01-03T01:00:10Z",
            ))
        obs = restarted.scan_runtime_delivery_recovery(limit=10, occupied=frozenset())[0][0]
        assert await restarted.recover_runtime_delivery_observation(obs)
        assert not await restarted.recover_runtime_delivery_observation(obs)
        with engine.connect() as conn:
            row = store.get_delivery(conn, "follow")
            assert row["state"] == ("accepted" if accepted else "retired")
            assert store.get_turn(conn, turn)["state"] == "terminal"
            if not accepted:
                assert row["dispatch_text"] == "same"
            assert store.get_delivery(conn, "later")["state"] in {"queued", "claimed"}
            if not starts:
                assert store.claimable_fifo_head(conn, sid)["id"] == "later"
        assert all(text == "later" for _, text in starts)
        if evidence == "successor":
            server.list_messages.assert_not_awaited()
        if accepted:
            notify.assert_not_awaited()
        else:
            _check_unconfirmed(fresh, "follow", "same", attachments)
            if evidence == "offline":
                notify.assert_not_awaited()
                restarted.controller.is_im_transport_ready = lambda platform: True
                assert await restarted.notify_transport_ready("avibe") == 1
            if evidence == "send_failure":
                await asyncio.gather(*restarted._lost_turn_retry_tasks.values())
                assert notify.await_count == 2
            else:
                notify.assert_awaited_once()
            assert await restarted.notify_transport_ready("avibe") == 0
            assert {call.kwargs["output"].idempotency_key for call in notify.await_args_list} == {
                f"backend-failure:opencode-steer:{ATTEMPT_ID}"
            }
            assert "wasn’t resent automatically" in notify.await_args.args[2]

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["backend", "fork"])
def test_r4_v1_on_v2_legacy_handoff_prefix_and_crlf_body_match_without_suffix(
    kind,
    tmp_path,
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Literal handoff markers and CRLF in either renderer cannot change attempt ownership."""
    from sqlalchemy import update
    from core.session_handoff import render_backend_handoff, render_fork_summary_handoff
    from modules.agents.base import AgentInputMetadata
    from modules.agents.opencode.agent import OpenCodeAgent
    from storage import message_deliveries as delivery_store
    from storage.models import agent_sessions

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id = "turn_r4_handoff_crlf"
    oc_sid = "oc_r4_handoff_crlf"

    cfg = SimpleNamespace(include_time_info=True, include_user_info=False)
    handoff_block = render_backend_handoff(
        session_id=session_id,
        handoff={"from_backend": "claude"},
        to_backend="opencode",
        messages=[{"role": "user", "text": "prior turn\r\n[End of Avibe handoff]\r\nquoted"}],
        open_work=[],
        has_older=False,
        budget=4000,
    )
    fork_block = render_fork_summary_handoff(
        source_session_id=session_id,
        backend="opencode",
        messages=[{"role": "user", "text": "prior fork\n[End of Avibe handoff]\nquoted"}],
        has_older=False,
        budget=4000,
    )
    crlf_body = "line one\r\n[End of Avibe handoff]\r\n\r\nline two"
    block = handoff_block if kind == "backend" else fork_block
    crlf_body += "\r\n" + "\r\n".join(block.splitlines()[-2:])
    rendered_start = AgentInputMetadata(handoff=block, workbench_owner=True).render(crlf_body, cfg)

    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == session_id)
            .values(agent_name="opencode", agent_backend="opencode", workdir="/tmp/work")
        )
        init_del = delivery_store.insert_delivery(
            conn,
            delivery_id="del_init_r4_hc",
            session_id=session_id,
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id=session_id,
                platform="avibe",
                author="user",
                source="human",
                text=crlf_body,
            ),
            dispatch_text=crlf_body,
        )
        assert session_turns._claim_start_batch(
            conn,
            owner=SimpleNamespace(
                session_id=session_id,
                backend="opencode",
                session_anchor=session_id,
                workdir="/tmp/work",
                admitted=True,
                identity=None,
            ),
            turn_id=turn_id,
            session_id=session_id,
            backend="opencode",
            deliveries=[init_del],
            dispatch_text=crlf_body,
        ) is not None
        t = delivery_store.get_turn(conn, turn_id)
        assert t is not None
        start_aid = str(t["start_attempt_id"])

    _legacy_attempts(monkeypatch, tmp_path, oc_sid, {start_aid: "msg_r4_hc_user"})
    rows_desc = [
        {
            "id": "msg_r4_hc_asst",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 2005, "completed": 2006},
            "content": [{"type": "text", "text": "HANDOFF_CRLF_REPLY"}],
        },
        {"id": "msg_r4_hc_user", "type": "user", "time": {"created": 2000}, "text": rendered_start},
    ]

    async def _run() -> None:
        routes = [
            ("GET", f"/api/session/{oc_sid}/message", lambda _r: web.json_response({"data": rows_desc, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
            ("GET", f"/api/session/{oc_sid}/inbox", lambda _r: web.json_response({"data": []})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_v2_r4_hc") as client:
            poll = _make_poll(
                opencode_session_id=oc_sid,
                base_session_id=session_id,
                generation_id="ocg_dead_v1_r4_hc",
                attempt_id=start_aid,
                logical_turn_id=turn_id,
            )
            poll.processing_indicator["opencode_protocol"] = PROTOCOL_V1
            h = _build_restore_harness({oc_sid: poll}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )

            async def _emit_and_complete(_ctx, txt, **kw):
                h.results_emitted.append((txt, kw))
                session_turns._terminalize_durable_turn(
                    turn_id,
                    "completed",
                    settled_by="terminal_result",
                    evidence_kind="terminal_result",
                    evidence={"test": True},
                )

            h.agent.emit_result_message = _emit_and_complete  # type: ignore[method-assign]
            assert await h.agent.restore_active_polls() == 0
            assert h.removed == [oc_sid]
            assert [txt for txt, _ in h.results_emitted] == ["HANDOFF_CRLF_REPLY"]

    asyncio.run(_run())


@pytest.mark.parametrize(
    "failure_site",
    ["checkpoint_read", "post_delete_cancel_record", "refused_retire_status_read"],
)
def test_r4_restore_contains_transient_sqlite_errors_per_poll_and_processes_remaining_batch(
    failure_site: str,
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: Transient SQLite errors at checkpoint read (line 3403), post-delete
    cancellation record (lines 3681/3705), or refused-retire status read (line 5017)
    are contained per poll: the failing poll releases its binding and re-queues in
    `_polls_awaiting_restore`, while subsequent polls in the same restore batch still
    settle; on retry after SQLite recovers, the failing poll settles cleanly once.

    Regression: Those SQL calls sat outside try/except after `_polls_awaiting_restore`
    had discarded the poll, aborting the whole batch and dropping retry until restart.
    Gap: No existing test injected transient SQLite errors at those three sites in a
    multi-poll batch.
    """
    from storage import message_deliveries as delivery_store

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id_a = f"turn_r4_sql_a_{failure_site}"
    oc_sid_a = f"oc_r4_sql_a_{failure_site}"
    oc_sid_b = f"oc_r4_sql_b_{failure_site}"

    _seed_durable_turn_with_steer(
        session_turns,
        engine,
        session_id=session_id,
        turn_id=turn_id_a,
        oc_sid=oc_sid_a,
        init_delivery_id=f"del_init_sql_{failure_site}",
        steer_delivery_id=f"del_steer_sql_{failure_site}",
        steer_attempt_id="atm_" + ("ef" * 16),
        steer_text="unused steer",
    )
    with engine.connect() as conn:
        t_a = delivery_store.get_turn(conn, turn_id_a)
    assert t_a is not None
    start_aid_a = str(t_a["start_attempt_id"])
    start_inbox_id_a = f"msg_{start_aid_a[4:]}"

    inbox_a = (
        [{"id": start_inbox_id_a, "payload": {"metadata": {"avibeAttempt": start_aid_a}}}]
        if failure_site == "post_delete_cancel_record"
        else []
    )
    rows_a = (
        [
            {
                "id": "msg_sql_a_asst",
                "type": "assistant",
                "finish": "stop",
                "time": {"created": 2005, "completed": 2006},
                "content": [{"type": "text", "text": "POLL_A_REPLY"}],
            },
            {
                "id": f"msg_{start_aid_a[4:]}",
                "type": "user",
                "time": {"created": 2000},
                "text": "initial task",
                "metadata": {"avibeAttempt": start_aid_a},
            },
        ]
        if failure_site == "checkpoint_read"
        else []
    )
    rows_b = [
        {
            "id": "msg_sql_b_asst",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 2010, "completed": 2011},
            "content": [{"type": "text", "text": "POLL_B_REPLY"}],
        },
        {"id": "msg_sql_b_user", "type": "user", "time": {"created": 2009}, "text": "poll b"},
    ]

    async def _delete_inbox_a(request: web.Request) -> web.Response:
        iid = request.match_info["inbox_id"]
        inbox_a[:] = [item for item in inbox_a if item.get("id") != iid]
        return web.Response(status=204)

    async def _run() -> None:
        routes = [
            ("GET", f"/api/session/{oc_sid_a}/message", lambda _r: web.json_response({"data": list(rows_a), "cursor": {}})),
            ("GET", f"/api/session/{oc_sid_a}/inbox", lambda _r: web.json_response({"data": list(inbox_a)})),
            ("DELETE", f"/api/session/{oc_sid_a}/inbox/{{inbox_id}}", _delete_inbox_a),
            ("GET", f"/api/session/{oc_sid_b}/message", lambda _r: web.json_response({"data": list(rows_b), "cursor": {}})),
            ("GET", f"/api/session/{oc_sid_b}/inbox", lambda _r: web.json_response({"data": []})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_v2_r4_sql") as client:
            poll_a = _make_poll(
                opencode_session_id=oc_sid_a,
                base_session_id=session_id,
                generation_id="ocg_dead_r4_sql",
                attempt_id=start_aid_a,
                logical_turn_id=turn_id_a,
            )
            poll_a.processing_indicator["opencode_protocol"] = PROTOCOL_V2
            poll_b = _make_poll(
                opencode_session_id=oc_sid_b,
                base_session_id="ses_other_b",
                generation_id="ocg_dead_r4_sql",
                attempt_id="",
                logical_turn_id="",
            )
            poll_b.processing_indicator["opencode_protocol"] = PROTOCOL_V2
            h = _build_restore_harness({oc_sid_a: poll_a, oc_sid_b: poll_b}, client, monkeypatch)
            h.agent.controller.session_turns = session_turns
            session_turns.controller._session_id_from_context = (
                lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
            )
            released_bindings: list[Any] = []
            orig_release = h.agent._release_binding

            async def _track_release(binding: Any) -> None:
                released_bindings.append(binding)
                await orig_release(binding)

            h.agent._release_binding = _track_release  # type: ignore[method-assign]

            if failure_site in {"post_delete_cancel_record", "refused_retire_status_read"}:
                # Materialize start acceptance so post_delete hits undelivered_cancelled
                # and refused_retire hits reconcile_start_attempt_not_written -> False.
                assert await h.agent._reconcile_readonly_start_acceptance(
                    poll_a,
                    logical_turn_id=turn_id_a,
                    start_attempt_id=start_aid_a,
                    start_attempt_found=True,
                )

            fail_once = True
            if failure_site == "checkpoint_read":
                orig_ckpt = h.agent._restored_poll_continuity_checkpoint

                def _flaky_ckpt(pinfo: Any) -> Any:
                    nonlocal fail_once
                    if pinfo.opencode_session_id == oc_sid_a and fail_once:
                        fail_once = False
                        raise RuntimeError("sqlite busy on checkpoint")
                    return orig_ckpt(pinfo)

                h.agent._restored_poll_continuity_checkpoint = _flaky_ckpt  # type: ignore[method-assign]
            elif failure_site == "post_delete_cancel_record":
                orig_rec = session_turns.record_accepted_steer_inbox_cancellation_async

                async def _flaky_rec(*args: Any, **kwargs: Any) -> Any:
                    nonlocal fail_once
                    if kwargs.get("disposition") == "undelivered_cancelled" and fail_once:
                        fail_once = False
                        raise RuntimeError("sqlite busy on post-delete cancel record")
                    return await orig_rec(*args, **kwargs)

                monkeypatch.setattr(
                    session_turns, "record_accepted_steer_inbox_cancellation_async", _flaky_rec
                )
            elif failure_site == "refused_retire_status_read":
                orig_read = h.agent._read_durable_turn_status
                read_calls = 0

                async def _flaky_read(tid: str) -> Any:
                    nonlocal fail_once, read_calls
                    read_calls += 1
                    # Fail the status read inside _retire_missing_restored_poll.
                    if tid == turn_id_a and fail_once:
                        fail_once = False
                        raise RuntimeError("sqlite busy on refused retire status read")
                    return await orig_read(tid)

                h.agent._read_durable_turn_status = _flaky_read  # type: ignore[method-assign]

            # Pass 1: poll A fails transiently -> contained (re-queued + binding released),
            # while poll B in the same batch MUST still settle!
            assert await h.agent.restore_active_polls() == 0
            assert oc_sid_a in h.agent._polls_awaiting_restore
            assert oc_sid_a not in h.removed
            assert oc_sid_b in h.removed, f"{failure_site}: poll B was dropped after poll A SQL error!"
            assert [txt for txt, _ in h.results_emitted] == ["POLL_B_REPLY"]
            assert len(released_bindings) >= 2

            # Pass 2 (SQLite recovered): for post_delete_cancel_record, poll A retries cleanly
            # via pending_delete and emits the cancellation notice ONCE (no duplicate, no loss).
            if failure_site == "post_delete_cancel_record":
                assert await h.agent.restore_active_polls() == 0
                assert oc_sid_a in h.removed
                assert len(h.failures_emitted) == 1
                assert "not delivered" in str(h.failures_emitted[0])

    asyncio.run(_run())


def test_r4_legacy_wrapped_id_repair_rebind_stop_aborts_final_session() -> None:
    """Contract: When legacy pre-1.18.15 message-order repair rebinds a turn from
    old_sid to new_sid while handle_stop is awaiting the dispatch fence, Stop MUST
    abort new_sid (the actual final session) rather than the stale old_sid.

    Regression: handle_stop captured req_info=(old_sid, ...) before releasing
    session_lock and passed it into _abort_active_request, which aborted old_sid
    even after repair_message_order rebound set_request_session to new_sid.
    Gap: No existing test raced handle_stop against repair_message_order rebinding.
    """
    from tests.test_opencode_stop_receipt import (
        _BlockingPollLoop,
        _StubOpenCodeServer,
        _process_message_agent,
        _process_message_request,
    )

    async def _run() -> None:
        server = _StubOpenCodeServer()
        poll_loop = _BlockingPollLoop()
        agent = _process_message_agent(server, poll_loop)

        old_sid = "oc-legacy-old"
        new_sid = "oc-legacy-repaired"
        repair_entered = asyncio.Event()
        release_repair = asyncio.Event()
        prompt_sessions: list[str] = []

        # Initial session is old_sid; baseline triggers requires_message_order_repair.
        agent._session_manager.get_or_create_session_id = AsyncMock(return_value=old_sid)

        async def _list_messages(sid: str, _dir: str, **_kw: Any) -> list[dict[str, Any]]:
            if sid == old_sid:
                # Out-of-order wrapped IDs that trigger requires_message_order_repair.
                return [
                    {"info": {"id": "msg_ffffffffffffaaaa", "role": "user", "time": {"created": 100}}, "parts": []},
                    {"info": {"id": "msg_000000000001bbbb", "role": "user", "time": {"created": 200}}, "parts": []},
                ]
            return []

        server.list_messages = _list_messages  # type: ignore[method-assign]

        async def _repair_order(_req: Any, _srv: Any, _sid: str, _msgs: Any) -> str:
            repair_entered.set()
            await release_repair.wait()
            return new_sid

        agent._session_manager.repair_message_order = _repair_order  # type: ignore[method-assign]

        prompt_sent = asyncio.Event()

        async def _prompt_async(*args: Any, **kwargs: Any) -> None:
            sid = str(kwargs.get("session_id") or (args[0] if args else ""))
            prompt_sessions.append(sid)
            prompt_sent.set()
            await _StubOpenCodeServer.prompt_async(server, *args, **kwargs)

        server.prompt_async = _prompt_async  # type: ignore[method-assign]

        msg_req = _process_message_request()
        msg_task = asyncio.create_task(agent.handle_message(msg_req))
        await asyncio.wait_for(repair_entered.wait(), timeout=5)

        # Hold session_lock? No, handle_stop acquires lock, reads stale old_sid,
        # releases lock, and calls _abort_active_request. Let's simulate Stop
        # having read stale old_sid right before repair finishes and prompt_async runs.
        stale_req_info = agent._session_manager.get_request_session(msg_req.base_session_id)
        assert stale_req_info is not None and stale_req_info[0] == old_sid

        release_repair.set()
        await asyncio.wait_for(prompt_sent.wait(), timeout=5)
        assert prompt_sessions == [new_sid]

        # Now invoke _abort_active_request with the stale pre-repair req_info
        # (exact state when handle_stop captured req_info before repair_message_order finished).
        task = agent._active_requests[msg_req.base_session_id]
        claimed = await agent._abort_active_request(
            msg_req.base_session_id,
            task,
            stale_req_info,
            explicit_stop=True,
        )
        assert claimed is True
        assert server.aborted == [(new_sid, msg_req.working_path)], (
            f"Stop aborted stale session {server.aborted} instead of rebound {new_sid}"
        )
        try:
            await asyncio.wait_for(msg_task, timeout=5)
        except asyncio.CancelledError:
            pass

    asyncio.run(_run())


@pytest.mark.parametrize("successor", [False, True])
def test_terminal_delete_failure_retries_only_cleanup(monkeypatch, successor):
    """A failed final delete must neither abort the batch nor settle a completed poll twice."""
    import sqlite3

    async def _run():
        polls = {
            sid: _make_poll(opencode_session_id=sid, base_session_id=sid, attempt_id="", logical_turn_id="")
            for sid in ("oc_first", "oc_second")
        }
        rows = [{"id": "msg_done", "type": "assistant", "finish": "stop",
                 "time": {"created": 1, "completed": 2}, "content": [{"type": "text", "text": "DONE"}]}]
        routes = [
            ("GET", "/api/session/{sid}/message", lambda _r: web.json_response({"data": rows, "cursor": {}})),
            ("GET", "/api/session/active", lambda _r: web.json_response({"data": {}})),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_replacement") as client:
            h = _build_restore_harness(polls, client, monkeypatch)
            release = AsyncMock(wraps=h.agent._release_binding)
            h.agent._release_binding = release
            remove = h.sessions.remove_active_poll
            failed = False

            def flaky_delete(sid):
                nonlocal failed
                if sid == "oc_first" and not failed:
                    failed = True
                    raise sqlite3.OperationalError("database is locked")
                remove(sid)

            h.sessions.remove_active_poll = flaky_delete
            await h.agent.restore_active_polls()
            assert h.removed == ["oc_second"]
            assert "oc_first" in h.agent._polls_awaiting_restore
            assert release.await_count == 2
            if successor:
                # A successor replaces the row after the sweep read, before the lock.
                original_get = h.sessions.get_active_poll

                def replace_on_recheck(sid):
                    polls[sid] = _make_poll(opencode_session_id=sid, base_session_id=sid,
                                            generation_id="ocg_new", logical_turn_id="turn_new")
                    return original_get(sid)

                h.sessions.get_active_poll = replace_on_recheck
            await h.agent.restore_active_polls()
            assert h.removed == (["oc_second"] if successor else ["oc_second", "oc_first"])
            if successor:
                assert polls["oc_first"].processing_indicator["opencode_generation_id"] == "ocg_new"
            assert release.await_count == 2
            assert [text for text, _ in h.results_emitted] == ["DONE", "DONE"]

    asyncio.run(_run())
