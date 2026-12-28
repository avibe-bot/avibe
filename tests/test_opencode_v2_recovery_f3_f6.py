"""OpenCode restart, delivery, cancellation and migration contracts."""

from __future__ import annotations

import asyncio
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from sqlalchemy.exc import OperationalError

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
from modules.agents.opencode.restart_resume import checkpoint as opencode_checkpoint
from modules.agents.opencode.server import (
    PROTOCOL_V1,
    native_message_id_for_attempt,
    native_part_id_for_attempt,
)
from modules.agents.opencode.session import (
    OPENCODE_CONTINUITY_MARKER,
    is_session_v2_touched,
    mark_session_v2_touched,
)
from modules.agents.opencode.v2_client import (
    PROTOCOL_V2,
    OpenCodeV2ServerClient,
    _normalize_v2_parts,
)
from modules.im import MessageContext
from storage import message_deliveries as delivery_store
from storage.sessions_service import SQLiteSessionsService
from storage.turn_resume_checkpoints import SQLiteTurnResumeCheckpointStore
from tests.opencode_generation_fakes import FakeBinding, serve_opencode_agent
from tests.test_session_delivery_fsm import _fsm_schema_template, managers  # noqa: F401 -- fixture dependencies

ATTEMPT_ID = "atm_" + ("ab12cd34" * 4)
ATTEMPT_MSG_ID = "msg_" + ("ab12cd34" * 4)
ATTEMPT_PART_ID = "prt_" + ("ab12cd34" * 4)


# Shared recovery fixtures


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


def _start_message(text):
    return {
        "id": ATTEMPT_MSG_ID, "type": "user", "time": {"created": 2000},
        "text": text, "metadata": {"avibeAttempt": ATTEMPT_ID},
    }


def _reply(message_id, text, created):
    return {
        "id": message_id, "type": "assistant", "finish": "stop",
        "time": {"created": created, "completed": created + 1},
        "content": [{"type": "text", "text": text}],
    }


def _idle_routes(sid, rows_desc, *, inbox=None, inbox_handler=None):
    async def history(_request):
        return web.json_response({"data": rows_desc, "cursor": {}})

    async def active(_request):
        return web.json_response({"data": {}})

    async def pending(_request):
        return web.json_response({"data": inbox or []})

    return [
        ("GET", f"/api/session/{sid}/message", history),
        ("GET", "/api/session/active", active),
        ("GET", f"/api/session/{sid}/inbox", inbox_handler or pending),
    ]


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
    *,
    session_turns=None,
):
    removed: list[str] = []
    cas_deleted: list[str] = []
    markers: dict[tuple[str, str, str, str], Any] = {}
    restore_running_calls: list[str] = []
    fail_turn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    not_written_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    results_emitted: list[tuple[str, dict[str, Any]]] = []
    failures_emitted: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    outputs_emitted: list[Any] = []
    marked_active: list[tuple[str, str]] = []
    marked_inactive: list[tuple[str, str]] = []
    owner_cas_calls: list[tuple[str, tuple[str, ...]]] = []
    cleanup_events: list[tuple[str, str]] = []
    before_owner_cas: list[Any] = [None]

    async def _mark_active(sid: str) -> None:
        server.active_run_sessions.add(sid)
        marked_active.append((server.generation_id, sid))

    async def _mark_inactive(sid: str) -> None:
        server.active_run_sessions.discard(sid)
        marked_inactive.append((server.generation_id, sid))
        cleanup_events.append(("mark_run_inactive", sid))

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

        def remove_active_poll_if_owner(
            self,
            sid: str,
            expected_owner: tuple[Any, ...],
        ) -> bool:
            from storage.sessions_service import normalize_poll_owner

            normalized_expected = tuple(
                str(value) for value in expected_owner
            )
            owner_cas_calls.append((sid, normalized_expected))
            cleanup_events.append(("owner_cas", sid))
            hook = before_owner_cas[0]
            if hook is not None:
                hook()
            current = polls.get(sid)
            if current is None:
                return True
            if normalize_poll_owner(current) != normalized_expected:
                return False
            polls.pop(sid, None)
            cas_deleted.append(sid)
            return True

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
            read_turn_status_async=AsyncMock(return_value=None),
            schedule_native_start=lambda *a, **k: None,
            turn_inbox_attempt_ids_async=AsyncMock(return_value=set()),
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
    if session_turns is not None:
        controller.session_turns = session_turns
        session_turns.controller._session_id_from_context = (
            lambda ctx: str((ctx.platform_specific or {}).get("agent_session_id") or "") or None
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
    fail_mock = AsyncMock(side_effect=lambda *a, **k: failures_emitted.append((a, k)))
    monkeypatch.setattr(poll_loop_mod, "emit_backend_failure", fail_mock)
    monkeypatch.setattr(agent_mod, "emit_backend_failure", fail_mock)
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
    runtime.retirement_generation = lambda _generation_id: ("live", server)
    return SimpleNamespace(
        agent=agent,
        sessions=sessions,
        runtime=runtime,
        removed=removed,
        cas_deleted=cas_deleted,
        markers=markers,
        restore_running_calls=restore_running_calls,
        fail_turn_calls=fail_turn_calls,
        not_written_calls=not_written_calls,
        results_emitted=results_emitted,
        failures_emitted=failures_emitted,
        outputs_emitted=outputs_emitted,
        marked_active=marked_active,
        marked_inactive=marked_inactive,
        owner_cas_calls=owner_cas_calls,
        cleanup_events=cleanup_events,
        before_owner_cas=before_owner_cas,
    )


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


@asynccontextmanager
async def _completed_session(reader, writer, generation_id, start_id):
    if reader == PROTOCOL_V1:
        messages = [
            {
                "info": {"id": start_id, "role": "user", "time": {"created": 2000}},
                "parts": [{"id": ATTEMPT_PART_ID, "type": "text", "text": "run task"}],
            },
            {
                "info": {"id": "msg_done", "role": "assistant", "finish": "stop",
                         "time": {"created": 2001, "completed": 2002}},
                "parts": [{"id": "prt_done", "type": "text", "text": "Offline completed reply"}],
            },
        ]
        yield _FakeV1Server(generation_id, messages, {"type": "idle"})
        return

    start = _start_message("run task")
    if writer == PROTOCOL_V1:
        # Migration preserves the user message, not V1's attempt-bearing text part.
        start = {"id": start_id, "type": "user", "time": {"created": 2000}, "text": "run task"}
    rows = [_reply("msg_done", "Offline completed reply", 2001), start, _reply("msg_prev", "prev", 1000)]
    async with _loopback_v2_client(_idle_routes("oc_done", rows), generation_id=generation_id) as client:
        yield client


def _complete_on_emit(h, session_turns, turn_id):
    async def emit(_ctx, txt, **kw):
        h.results_emitted.append((txt, kw))
        session_turns._terminalize_durable_turn(
            turn_id, "completed", settled_by="terminal_result", evidence_kind="terminal_result", evidence={"test": True},
        )

    h.agent.emit_result_message = emit


def _retirement_identity(
    poll: ActivePollInfo,
    agent: OpenCodeAgent,
    *,
    roundtrip_path=None,
) -> dict[str, Any]:
    generation_id = str(
        poll.processing_indicator.get("opencode_generation_id") or ""
    )
    steering = poll.processing_indicator["opencode_native_steering"]
    checkpoint = {
        "turn_id": steering["logical_turn_id"],
        "session_id": poll.base_session_id,
        "backend": "opencode",
        "effects": [],
        "retirement": {
            "state": "requested",
            "identity": {
                "backend": "opencode",
                "logical_turn_id": steering["logical_turn_id"],
                "native_turn_id": (
                    f"opencode:{poll.opencode_session_id}:{generation_id}"
                ),
                "native_session_id": poll.opencode_session_id,
                "generation_id": generation_id,
                "base_session_id": poll.base_session_id,
                "working_path": poll.working_path,
                "poll_owner": list(agent._poll_owner(poll)),
            },
            "attempt": {"disposition": "pending"},
        },
    }
    if roundtrip_path is None:
        return checkpoint
    service = SQLiteSessionsService(roundtrip_path)
    try:
        store = SQLiteTurnResumeCheckpointStore(service.engine)
        store.upsert(checkpoint)
        persisted = store.get(steering["logical_turn_id"])
        assert persisted is not None
        return persisted
    finally:
        service.close()


@pytest.mark.parametrize(
    "restore_route",
    [
        pytest.param("dead-generation", id="dead-generation"),
        pytest.param("live-missing-start", id="live-missing-start"),
        pytest.param("ordinary-reattach", id="ordinary-reattach"),
    ],
)
def test_retirement_gate_precedes_every_competing_restore_route(
    monkeypatch: pytest.MonkeyPatch,
    restore_route: str,
) -> None:
    """MESSAGE-DELIVERY-353: a fenced poll cannot bypass the single restore gate."""

    async def _run() -> None:
        poll = _make_poll(generation_id="generation-original")
        live_generation = restore_route != "dead-generation"
        status = {"type": "busy"} if restore_route == "ordinary-reattach" else {"type": "idle"}
        messages = (
            [
                {
                    "info": {
                        "id": ATTEMPT_MSG_ID,
                        "role": "user",
                        "time": {"created": 2000},
                    },
                    "parts": [
                        {
                            "id": ATTEMPT_PART_ID,
                            "type": "text",
                            "text": "run task",
                        }
                    ],
                }
            ]
            if restore_route == "ordinary-reattach"
            else []
        )
        server = _FakeV1Server(
            "generation-original" if live_generation else "generation-replacement",
            messages,
            status,
        )
        gate = AsyncMock(return_value=False)
        h = _build_restore_harness(
            {poll.opencode_session_id: poll},
            server,
            monkeypatch,
        )
        h.agent.controller.session_turns.gate_opencode_restart_poll = gate
        missing_start = AsyncMock()
        h.agent._retire_live_missing_start_poll = missing_start

        assert await h.agent.restore_active_polls() == 0

        gate.assert_awaited_once()
        gated = gate.await_args.args[0]
        assert gated["logical_turn_id"] == "turn_1"
        assert gated["native_session_id"] == "oc_sess"
        assert gated["generation_id"] == "generation-original"
        assert (
            gated["native_turn_id"]
            == "opencode:oc_sess:generation-original"
        )
        assert len(gated["poll_owner"]) == 5
        assert all(isinstance(value, str) for value in gated["poll_owner"])
        assert h.fail_turn_calls == []
        assert h.not_written_calls == []
        assert h.restore_running_calls == []
        assert h.agent._active_requests == {}
        assert h.sessions.get_active_poll(poll.opencode_session_id) is poll
        missing_start.assert_not_awaited()

    asyncio.run(_run())


def test_restore_gate_database_busy_defers_one_poll_and_continues_the_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MESSAGE-DELIVERY-354: one busy gate cannot strand unrelated durable polls."""

    async def _run() -> None:
        first = _make_poll(
            opencode_session_id="oc-busy",
            base_session_id="ses-busy",
            logical_turn_id="turn-busy",
        )
        second = _make_poll(
            opencode_session_id="oc-next",
            base_session_id="ses-next",
            logical_turn_id="turn-next",
        )
        server = _FakeV1Server(
            "ocg_dead_original",
            [],
            {"type": "idle"},
        )
        busy = OperationalError(
            "BEGIN IMMEDIATE",
            {},
            RuntimeError("database is locked"),
        )
        gate = AsyncMock(side_effect=[busy, False])
        h = _build_restore_harness(
            {
                first.opencode_session_id: first,
                second.opencode_session_id: second,
            },
            server,
            monkeypatch,
        )
        h.agent.controller.session_turns.gate_opencode_restart_poll = gate

        assert await h.agent.restore_active_polls() == 0

        assert gate.await_count == 2
        assert "oc-busy" in h.agent._polls_awaiting_restore
        assert h.sessions.get_active_poll("oc-next") is second
        assert h.fail_turn_calls == []
        assert h.not_written_calls == []
        assert h.restore_running_calls == []

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("failure_point", "expected_invoked"),
    [
        pytest.param("foreign-owner", False, id="precondition-blocked"),
        pytest.param("adoption-timeout", False, id="pre-invocation-timeout"),
        pytest.param("native-timeout", True, id="native-call-unknown"),
    ],
)
def test_active_abort_receipt_records_whether_native_abort_was_invoked(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    failure_point: str,
    expected_invoked: bool,
) -> None:
    """MESSAGE-DELIVERY-353: durable unknown is committed immediately before abort."""

    async def _run() -> None:
        poll = _make_poll()
        server = _FakeV1Server(
            "ocg_dead_original",
            [],
            {"type": "busy"},
        )
        if failure_point == "native-timeout":
            server.abort_session = AsyncMock(
                side_effect=TimeoutError("native timeout")
            )
        h = _build_restore_harness(
            {poll.opencode_session_id: poll},
            server,
            monkeypatch,
        )
        if failure_point == "adoption-timeout":
            h.agent._ensure_adopted = AsyncMock(
                side_effect=TimeoutError("adoption timeout")
            )
        monkeypatch.setattr(
            agent_mod,
            "other_runtimes_live_records",
            lambda: (
                [{"generation_id": server.generation_id}]
                if failure_point == "foreign-owner"
                else []
            ),
        )
        before_abort = AsyncMock(return_value=True)

        receipt = await h.agent.retire_persisted_restart_owner(
            _retirement_identity(
                poll,
                h.agent,
                roundtrip_path=tmp_path / f"{failure_point}.sqlite",
            ),
            before_abort=before_abort,
        )

        assert receipt.details["abort_invoked"] is expected_invoked
        if expected_invoked:
            before_abort.assert_awaited_once()
            server.abort_session.assert_awaited_once()
        else:
            before_abort.assert_not_awaited()
            assert server.aborted == []

    asyncio.run(_run())


@pytest.mark.parametrize(
    "callback_behavior",
    [
        pytest.param(False, id="callback-refused"),
        pytest.param(
            OperationalError(
                "BEGIN IMMEDIATE",
                {},
                RuntimeError("database is locked"),
            ),
            id="callback-database-busy",
        ),
    ],
)
def test_active_abort_never_calls_native_when_invocation_claim_did_not_commit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    callback_behavior: object,
) -> None:
    """MESSAGE-DELIVERY-353: callback failure leaves native abort uninvoked."""

    async def _run() -> None:
        poll = _make_poll()
        server = _FakeV1Server(
            "ocg_dead_original",
            [],
            {"type": "busy"},
        )
        h = _build_restore_harness(
            {poll.opencode_session_id: poll},
            server,
            monkeypatch,
        )
        before_abort = (
            AsyncMock(side_effect=callback_behavior)
            if isinstance(callback_behavior, BaseException)
            else AsyncMock(return_value=callback_behavior)
        )

        receipt = await h.agent.retire_persisted_restart_owner(
            _retirement_identity(
                poll,
                h.agent,
                roundtrip_path=tmp_path / "callback.sqlite",
            ),
            before_abort=before_abort,
        )

        assert receipt.details["abort_invoked"] is False
        assert getattr(receipt.outcome, "value", receipt.outcome) == "unknown"
        before_abort.assert_awaited_once()
        assert server.aborted == []

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("generation_state", "owner_changed"),
    [
        pytest.param("live", False, id="live-owner-unchanged"),
        pytest.param("live", True, id="live-owner-replaced"),
        pytest.param("gone", False, id="dead-owner-unchanged"),
        pytest.param("gone", True, id="dead-owner-replaced"),
    ],
)
def test_passive_confirmation_cleans_only_the_exact_persisted_poll_owner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    generation_state: str,
    owner_changed: bool,
) -> None:
    """MESSAGE-DELIVERY-354: live and dead cleanup share one exact-owner fence."""

    async def _run() -> None:
        poll = _make_poll(
            generation_id="generation-original",
            attempt_id=None,
        )
        poll.started_at = 0.0
        server = _FakeV1Server(
            (
                "generation-original"
                if generation_state == "live"
                else "generation-replacement"
            ),
            [],
            {"type": "idle"},
        )
        stored_polls = {poll.opencode_session_id: poll}
        h = _build_restore_harness(
            stored_polls,
            server,
            monkeypatch,
        )
        h.runtime.retirement_generation = lambda _generation_id: (
            (generation_state, server)
            if generation_state == "live"
            else ("gone", None)
        )
        monkeypatch.setattr(agent_mod, "other_runtimes_live_records", lambda: [])
        checkpoint = _retirement_identity(
            poll,
            h.agent,
            roundtrip_path=tmp_path / f"{generation_state}-{owner_changed}.sqlite",
        )
        successor = _make_poll(
            generation_id="generation-successor",
            attempt_id="attempt-successor",
            logical_turn_id="turn-successor",
        )
        successor.started_at = 10.0
        if owner_changed:
            def replace_before_cas() -> None:
                stored_polls[poll.opencode_session_id] = successor

            h.before_owner_cas[0] = replace_before_cas

        receipt = await h.agent.confirm_persisted_restart_owner(checkpoint)

        outcome = getattr(receipt.outcome, "value", receipt.outcome)
        durable_owner = tuple(
            checkpoint["retirement"]["identity"]["poll_owner"]
        )
        assert h.removed == []
        assert h.owner_cas_calls == [
            (poll.opencode_session_id, durable_owner)
        ]
        if owner_changed:
            assert outcome == "unknown"
            assert h.sessions.get_active_poll(poll.opencode_session_id) is successor
            if generation_state == "live":
                assert h.marked_inactive == [
                    ("generation-original", poll.opencode_session_id)
                ]
            else:
                assert h.marked_inactive == []
        else:
            assert outcome == "retired"
            assert h.sessions.get_active_poll(poll.opencode_session_id) is None
            if generation_state == "live":
                assert h.marked_inactive == [
                    ("generation-original", poll.opencode_session_id)
                ]
            else:
                assert h.marked_inactive == []
        if generation_state == "live":
            assert h.cleanup_events == [
                ("mark_run_inactive", poll.opencode_session_id),
                ("owner_cas", poll.opencode_session_id),
            ]
        else:
            assert h.cleanup_events == [
                ("owner_cas", poll.opencode_session_id)
            ]

    asyncio.run(_run())


@pytest.mark.parametrize(
    "read_failure",
    [
        pytest.param("poll", id="poll-record"),
        pytest.param("generation", id="generation-record"),
        pytest.param("generation-api", id="generation-proof-api"),
        pytest.param("status", id="native-status"),
    ],
)
def test_passive_confirmation_treats_unreadable_owner_evidence_as_unknown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    read_failure: str,
) -> None:
    """MESSAGE-DELIVERY-354: unreadable evidence can never become proof."""

    async def _run() -> None:
        poll = _make_poll(attempt_id=None)
        poll.started_at = 0.0
        server = _FakeV1Server(
            "ocg_dead_original",
            [],
            {"type": "idle"},
        )
        h = _build_restore_harness(
            {poll.opencode_session_id: poll},
            server,
            monkeypatch,
        )
        monkeypatch.setattr(agent_mod, "other_runtimes_live_records", lambda: [])
        checkpoint = _retirement_identity(
            poll,
            h.agent,
            roundtrip_path=tmp_path / f"{read_failure}.sqlite",
        )
        if read_failure == "poll":
            h.sessions.get_active_poll = lambda _session_id: (_ for _ in ()).throw(
                RuntimeError("poll read failed")
            )
        elif read_failure == "generation":
            h.runtime.retirement_generation = lambda _generation_id: (
                _ for _ in ()
            ).throw(RuntimeError("generation read failed"))
        elif read_failure == "generation-api":
            del h.runtime.retirement_generation
        else:
            server.get_session_status = AsyncMock(
                side_effect=RuntimeError("status read failed")
            )

        receipt = await h.agent.confirm_persisted_restart_owner(checkpoint)

        assert getattr(receipt.outcome, "value", receipt.outcome) == "unknown"
        assert h.removed == []
        assert h.marked_inactive == []

    asyncio.run(_run())


def test_passive_confirmation_requires_a_durable_generation_identity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """MESSAGE-DELIVERY-354: legacy polls cannot prove their process is gone."""

    async def _run() -> None:
        poll = _make_poll(generation_id=None)
        server = _FakeV1Server(
            "generation-current",
            [],
            {"type": "idle"},
        )
        h = _build_restore_harness(
            {poll.opencode_session_id: poll},
            server,
            monkeypatch,
        )
        monkeypatch.setattr(agent_mod, "other_runtimes_live_records", lambda: [])
        checkpoint = _retirement_identity(
            poll,
            h.agent,
            roundtrip_path=tmp_path / "generation-missing.sqlite",
        )

        receipt = await h.agent.confirm_persisted_restart_owner(checkpoint)

        assert getattr(receipt.outcome, "value", receipt.outcome) == "unknown"
        assert receipt.reason == "generation_owner_unproven"
        assert h.sessions.get_active_poll(poll.opencode_session_id) is poll
        assert h.owner_cas_calls == []
        assert h.marked_inactive == []

    asyncio.run(_run())


@pytest.mark.parametrize(
    "first_failure",
    [
        pytest.param("status", id="native-status-unreadable"),
        pytest.param("exclusive", id="generation-still-shared"),
    ],
)
def test_force_stop_claim_waits_until_native_preflight_is_ready(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    first_failure: str,
) -> None:
    """MESSAGE-DELIVERY-354: failed preflight cannot spend the force-stop claim."""

    async def _run() -> None:
        poll = _make_poll()
        server = _FakeV1Server(
            "ocg_dead_original",
            [],
            {"type": "busy"},
        )
        server.caller_context_binding_path = lambda: str(
            tmp_path / "caller-context.json"
        )
        h = _build_restore_harness(
            {poll.opencode_session_id: poll},
            server,
            monkeypatch,
        )
        monkeypatch.setattr(agent_mod, "other_runtimes_live_records", lambda: [])
        if first_failure == "status":
            server.get_session_status = AsyncMock(
                side_effect=[
                    RuntimeError("status read failed"),
                    {"type": "busy"},
                ]
            )
            monkeypatch.setattr(
                agent_mod,
                "binding_is_exclusive",
                lambda *_args, **_kwargs: True,
            )
        else:
            server.get_session_status = AsyncMock(
                return_value={"type": "busy"}
            )
            exclusive = iter([False, True])
            monkeypatch.setattr(
                agent_mod,
                "binding_is_exclusive",
                lambda *_args, **_kwargs: next(exclusive),
            )
        async def force_stop_exclusive(
            generation_id: str,
            native_session_id: str,
            *,
            before_force_stop,
        ) -> bool:
            assert generation_id == "ocg_dead_original"
            assert native_session_id == poll.opencode_session_id
            assert await before_force_stop()
            return True

        h.runtime.force_stop_exclusive = AsyncMock(
            side_effect=force_stop_exclusive
        )
        before_force_stop = AsyncMock(return_value=True)
        checkpoint = _retirement_identity(
            poll,
            h.agent,
            roundtrip_path=tmp_path / f"force-stop-{first_failure}.sqlite",
        )

        first = await h.agent.confirm_persisted_restart_owner(
            checkpoint,
            allow_force_stop=True,
            before_force_stop=before_force_stop,
        )

        assert getattr(first.outcome, "value", first.outcome) == "unknown"
        before_force_stop.assert_not_awaited()
        h.runtime.force_stop_exclusive.assert_not_awaited()
        assert h.sessions.get_active_poll(poll.opencode_session_id) is poll

        second = await h.agent.confirm_persisted_restart_owner(
            checkpoint,
            allow_force_stop=True,
            before_force_stop=before_force_stop,
        )

        assert getattr(second.outcome, "value", second.outcome) == "retired"
        before_force_stop.assert_awaited_once()
        h.runtime.force_stop_exclusive.assert_awaited_once()
        force_stop_call = h.runtime.force_stop_exclusive.await_args
        assert force_stop_call.args == (
            "ocg_dead_original",
            poll.opencode_session_id,
        )
        assert callable(force_stop_call.kwargs["before_force_stop"])
        assert h.sessions.get_active_poll(poll.opencode_session_id) is None

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("claim_case", "expected_reason"),
    [
        pytest.param(
            "refused",
            "force_stop_not_claimed",
            id="durable-claim-refused",
        ),
        pytest.param(
            "error",
            "force_stop_claim_failed",
            id="durable-claim-failed",
        ),
    ],
)
def test_force_stop_claim_failure_stays_unproven(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    claim_case: str,
    expected_reason: str,
) -> None:
    """MESSAGE-DELIVERY-354: a failed durable claim cannot stop or prove."""

    async def _run() -> None:
        poll = _make_poll()
        server = _FakeV1Server(
            "ocg_dead_original",
            [],
            {"type": "busy"},
        )
        server.caller_context_binding_path = lambda: str(
            tmp_path / "caller-context.json"
        )
        h = _build_restore_harness(
            {poll.opencode_session_id: poll},
            server,
            monkeypatch,
        )
        monkeypatch.setattr(agent_mod, "other_runtimes_live_records", lambda: [])
        monkeypatch.setattr(
            agent_mod,
            "binding_is_exclusive",
            lambda *_args, **_kwargs: True,
        )

        async def force_stop_exclusive(
            _generation_id: str,
            _native_session_id: str,
            *,
            before_force_stop,
        ) -> bool:
            assert await before_force_stop() is False
            return False

        h.runtime.force_stop_exclusive = AsyncMock(
            side_effect=force_stop_exclusive
        )
        before_force_stop = (
            AsyncMock(return_value=False)
            if claim_case == "refused"
            else AsyncMock(side_effect=RuntimeError("database is locked"))
        )
        checkpoint = _retirement_identity(
            poll,
            h.agent,
            roundtrip_path=tmp_path / f"force-stop-claim-{claim_case}.sqlite",
        )

        result = await h.agent.confirm_persisted_restart_owner(
            checkpoint,
            allow_force_stop=True,
            before_force_stop=before_force_stop,
        )

        assert getattr(result.outcome, "value", result.outcome) == "unknown"
        assert result.reason == expected_reason
        before_force_stop.assert_awaited_once()
        h.runtime.force_stop_exclusive.assert_awaited_once()
        assert h.sessions.get_active_poll(poll.opencode_session_id) is poll

    asyncio.run(_run())


def _set_opencode_session(conn, session_id):
    from sqlalchemy import update
    from storage.models import agent_sessions

    conn.execute(
        update(agent_sessions)
        .where(agent_sessions.c.id == session_id)
        .values(agent_name="opencode", agent_backend="opencode", workdir="/tmp/work")
    )


def _human_message(session_id, text, content, *, source="human"):
    return delivery_store.message_snapshot(
        scope_id=None, session_id=session_id, platform="avibe", author="user", source=source, text=text, content=content,
    )


def _claim_start(conn, session_turns, session_id, turn_id, delivery_id, text, *, workdir="/tmp/work", content=None):
    delivery = delivery_store.insert_delivery(
        conn, delivery_id=delivery_id, session_id=session_id, priority="p3", state="queued",
        snapshot=_human_message(session_id, text, content), dispatch_text=text,
    )
    owner = SimpleNamespace(
        session_id=session_id, backend="opencode", session_anchor=session_id,
        workdir=workdir, admitted=True, identity=None,
    )
    assert session_turns._claim_start_batch(
        conn, owner=owner, turn_id=turn_id, session_id=session_id, backend="opencode",
        deliveries=[delivery], dispatch_text=text,
    ) is not None


def _insert_steer(conn, session_id, turn_id, delivery_id, text, *, attempt_id, native_turn, state, content=None):
    return delivery_store.insert_delivery(
        conn, delivery_id=delivery_id, session_id=session_id, priority="p3", state=state,
        snapshot=_human_message(session_id, text, content, source="user"), dispatch_text=text,
        current_attempt_id=attempt_id, current_attempt_kind="steer",
        current_target_turn_id=turn_id, current_expected_native_turn_id=native_turn,
    )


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

    with engine.begin() as conn:
        _set_opencode_session(conn, session_id)
        _claim_start(conn, session_turns, session_id, turn_id, init_delivery_id, "initial task")
        _insert_steer(
            conn, session_id, turn_id, steer_delivery_id, steer_text,
            attempt_id=steer_attempt_id, native_turn=f"opencode:{oc_sid}:ocg_dead_original",
            state="steering", content={"attachments": attachments or []},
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


@pytest.mark.parametrize("protocol", [PROTOCOL_V1, PROTOCOL_V2])
async def test_live_same_protocol_restore_reattaches_and_delivers(monkeypatch, protocol):
    sid, owner = "oc_done", "ocg_original"
    poll = _make_poll(
        opencode_session_id=sid,
        generation_id=owner,
        baseline_message_ids=["msg_prev"],
        attempt_id=ATTEMPT_ID,
        logical_turn_id="turn_live",
    )
    poll.processing_indicator["opencode_protocol"] = protocol
    async with _completed_session(protocol, protocol, owner, ATTEMPT_MSG_ID) as client:
        client.active_run_sessions.add(sid)
        client.prompt_async = AsyncMock()
        h = _build_restore_harness({sid: poll}, client, monkeypatch)
        assert await h.agent.restore_active_polls() == 1
        if h.agent._active_requests:
            await asyncio.gather(*h.agent._active_requests.values())
        assert [text for text, _ in h.results_emitted] == ["Offline completed reply"]
        assert h.removed == [sid]
        assert h.fail_turn_calls == []
        client.prompt_async.assert_not_awaited()
        assert is_session_v2_touched(h.sessions, "ses_wb", sid) is (protocol == PROTOCOL_V2)


async def test_resume_checkpoint_projection_does_not_occupy_controller_loop(
    monkeypatch,
):
    poll = _make_poll(
        opencode_session_id="oc_projection_worker",
        generation_id="ocg_projection_worker",
        baseline_message_ids=["msg_prev"],
    )
    projected = threading.Event()

    def project_in_worker(*_args, **kwargs):
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        assert kwargs["baseline_message_ids"] == {"msg_prev"}
        projected.set()
        raise ValueError("malformed checkpoint projection")

    monkeypatch.setattr(
        poll_loop_mod,
        "project_resume_checkpoint",
        project_in_worker,
    )
    async with _completed_session(
        PROTOCOL_V1,
        PROTOCOL_V1,
        "ocg_projection_worker",
        ATTEMPT_MSG_ID,
    ) as server:
        server.active_run_sessions.add("oc_projection_worker")
        h = _build_restore_harness(
            {"oc_projection_worker": poll},
            server,
            monkeypatch,
        )
        assert await h.agent.restore_active_polls() == 1
        await asyncio.gather(*h.agent._active_requests.values())

    assert projected.is_set()
    assert [text for text, _ in h.results_emitted] == ["Offline completed reply"]
    assert h.removed == ["oc_projection_worker"]
    assert h.fail_turn_calls == []


@pytest.mark.parametrize(
    "cut_point,cut_messages,effect_count_at_cut",
    [
        pytest.param(
            "model_output",
            [
                {
                    "info": {
                        "id": "msg_streaming",
                        "role": "assistant",
                        "time": {"created": 2001},
                    },
                    "parts": [{"id": "prt_text", "type": "text", "text": "working"}],
                }
            ],
            0,
            id="model-output",
        ),
        pytest.param(
            "tool_running",
            [
                {
                    "info": {
                        "id": "msg_tool_running",
                        "role": "assistant",
                        "time": {"created": 2001},
                    },
                    "parts": [
                        {
                            "id": "prt_effect",
                            "callID": "call_effect",
                            "type": "tool",
                            "tool": "write",
                            "state": {
                                "status": "running",
                                "input": {"file_path": "/tmp/effect"},
                            },
                        }
                    ],
                }
            ],
            1,
            id="tool-running",
        ),
        pytest.param(
            "tool_result_committed",
            [
                {
                    "info": {
                        "id": "msg_tool_done",
                        "role": "assistant",
                        "time": {"created": 2001, "completed": 2002},
                        "finish": "tool-calls",
                    },
                    "parts": [
                        {
                            "id": "prt_effect",
                            "callID": "call_effect",
                            "type": "tool",
                            "tool": "write",
                            "state": {
                                "status": "completed",
                                "input": {"file_path": "/tmp/effect"},
                                "output": "written",
                            },
                        }
                    ],
                }
            ],
            1,
            id="tool-result-committed",
        ),
    ],
)
async def test_surviving_generation_resumes_same_turn_at_all_cut_points(
    managers,
    monkeypatch,
    cut_point,
    cut_messages,
    effect_count_at_cut,
):
    """MESSAGE-DELIVERY-348, MESSAGE-DELIVERY-349, and MESSAGE-DELIVERY-350:
    a proved-live generation is polled in place.
    """

    turns, _other, engine, _engine_b, starts = managers
    session_id = "ses_fsm"
    turn_id = f"turn_resume_{cut_point}"
    delivery_id = f"delivery_resume_{cut_point}"
    oc_sid = f"oc_resume_{cut_point}"
    generation_id = "ocg_surviving"
    native_turn_id = f"opencode:{oc_sid}:{generation_id}"

    with engine.begin() as conn:
        _set_opencode_session(conn, session_id)
        _claim_start(
            conn,
            turns,
            session_id,
            turn_id,
            delivery_id,
            "perform one effect and finish",
        )
        claimed = delivery_store.get_turn(conn, turn_id)
        assert claimed is not None
        bound = delivery_store.bind_native_start(
            conn,
            turn_id,
            expected_version=int(claimed["version"]),
            runtime_key=oc_sid,
            runtime_turn_id=native_turn_id,
            native_turn_id=native_turn_id,
        )
        assert bound is not None
        assert delivery_store.materialize_start_acceptance(
            conn,
            turn_id=turn_id,
            evidence={"kind": "native_start"},
        )
        start_attempt_id = str(bound["start_attempt_id"])

    poll = _make_poll(
        opencode_session_id=oc_sid,
        base_session_id=session_id,
        generation_id=generation_id,
        attempt_id=start_attempt_id,
        logical_turn_id=turn_id,
    )
    poll.processing_indicator["opencode_protocol"] = PROTOCOL_V1
    projected = opencode_checkpoint(poll, cut_messages)
    assert projected is not None
    await turns.record_turn_resume_checkpoint(projected)
    final_messages = [
        {
            "info": {
                "id": native_message_id_for_attempt(start_attempt_id),
                "role": "user",
                "time": {"created": 2000},
            },
            "parts": [
                {
                    "id": native_part_id_for_attempt(start_attempt_id),
                    "type": "text",
                    "text": "perform one effect and finish",
                }
            ],
        },
        {
            "info": {
                "id": "msg_final",
                "role": "assistant",
                "finish": "stop",
                "time": {"created": 2010, "completed": 2011},
            },
            "parts": [{"id": "prt_final", "type": "text", "text": "Finished once"}],
        }
    ]
    server = _FakeV1Server(generation_id, final_messages, {"type": "idle"})
    server.active_run_sessions.add(oc_sid)
    server.effect_executions = effect_count_at_cut

    async def replayed_prompt(**_kwargs):
        server.effect_executions += 1

    server.prompt_async = AsyncMock(side_effect=replayed_prompt)
    monkeypatch.setattr(poll_loop_mod, "_speaks", lambda _turn_id: False)
    h = _build_restore_harness({oc_sid: poll}, server, monkeypatch, session_turns=turns)
    h.agent.controller._delivery_recovery_complete = asyncio.Event()
    _complete_on_emit(h, turns, turn_id)

    assert await asyncio.wait_for(h.agent.restore_active_polls(), timeout=3) == 1
    assert h.agent._active_requests
    turns._active_identity = lambda backend, session, logical: (
        (logical, native_turn_id)
        if backend == "opencode" and session == session_id and logical == turn_id
        else None
    )
    assert await asyncio.wait_for(
        turns.recover_durable_delivery_state(
            session_id,
            service_restart=True,
        ),
        timeout=3,
    ) == [session_id]
    with engine.connect() as conn:
        recovered = delivery_store.get_turn(conn, turn_id)
        assert recovered is not None
        assert recovered["state"] == "active"
        assert recovered["id"] == turn_id
        assert recovered["native_turn_id"] == native_turn_id
    assert starts == []

    h.agent.controller._delivery_recovery_complete.set()
    await asyncio.wait_for(
        asyncio.gather(*h.agent._active_requests.values()),
        timeout=3,
    )

    server.prompt_async.assert_not_awaited()
    assert server.effect_executions == effect_count_at_cut
    assert [text for text, _kwargs in h.results_emitted] == ["Finished once"]
    assert h.outputs_emitted == []
    with engine.connect() as conn:
        terminal = delivery_store.get_turn(conn, turn_id)
        assert terminal is not None and terminal["state"] == "terminal"
    assert SQLiteTurnResumeCheckpointStore(engine).get(turn_id) is None


def test_adopted_live_v2_idle_unfinished_reconciles_boundedly_without_hang(monkeypatch):
    async def _run() -> None:
        rows_desc = [_start_message("run task")]
        routes = _idle_routes("oc_live_idle", rows_desc)
        async with _loopback_v2_client(routes, generation_id="ocg_live") as client:
            client.active_run_sessions.add("oc_live_idle")
            poll = _make_poll(
                opencode_session_id="oc_live_idle",
                generation_id="ocg_live",
                logical_turn_id="turn_live_idle",
            )
            poll.processing_indicator["opencode_protocol"] = PROTOCOL_V2
            h = _build_restore_harness({"oc_live_idle": poll}, client, monkeypatch)
            assert await h.agent.restore_active_polls() == 1
            await asyncio.wait_for(asyncio.gather(*h.agent._active_requests.values()), timeout=2.0)
            assert h.removed == ["oc_live_idle"]
            assert len(h.failures_emitted) == 1

    asyncio.run(_run())


@pytest.mark.parametrize(
    "case,poll_protocol,server_protocol,expected_reason",
    [
        pytest.param("dead-v2", PROTOCOL_V2, PROTOCOL_V2, "original_generation_lost", id="dead-v2"),
        pytest.param("dead-v1", PROTOCOL_V1, PROTOCOL_V1, "original_generation_lost", id="dead-v1"),
        pytest.param("v1-to-v2", PROTOCOL_V1, PROTOCOL_V2, "cross_version_restart", id="v1-to-v2"),
        pytest.param("unmarked-to-v2", None, PROTOCOL_V2, "cross_version_restart", id="unmarked-to-v2"),
    ],
)
async def test_dead_or_cross_version_restore_cancels_own_inbox_and_fails_turn(
    managers,
    monkeypatch,
    tmp_path,
    case,
    poll_protocol,
    server_protocol,
    expected_reason,
):
    turns, _, engine, _, _starts = managers
    session_id = "ses_fsm"
    turn_id = f"turn_{case}"
    oc_sid = f"oc_{case}"
    accepted_aid = "atm_" + ("11223344" * 4)
    pending_aid = "atm_" + ("55667788" * 4)
    attachments = _notes_attachment(engine, tmp_path)

    with engine.begin() as conn:
        _set_opencode_session(conn, session_id)
        _claim_start(conn, turns, session_id, turn_id, "del_init", "initial task")
        start_aid = str(delivery_store.get_turn(conn, turn_id)["start_attempt_id"])
        _insert_steer(
            conn, session_id, turn_id, "del_acc_steer", "accepted followup",
            attempt_id=accepted_aid, native_turn=f"opencode:{oc_sid}:ocg_dead_original", state="steering",
        )
        delivery_store.materialize_steer_acceptance(
            conn,
            leader_delivery_id="del_acc_steer",
            expected_attempt_id=accepted_aid,
            turn_id=turn_id,
            evidence={"kind": "pre_crash_accepted"},
        )
        _insert_steer(
            conn, session_id, turn_id, "del_pend_steer", "pending followup",
            attempt_id=pending_aid, native_turn=f"opencode:{oc_sid}:ocg_dead_original",
            state="steering", content={"attachments": attachments},
        )

    interrupted_notices: list[tuple] = []
    monkeypatch.setattr(
        turns,
        "_report_interrupted_turn",
        AsyncMock(side_effect=lambda *a, **k: interrupted_notices.append((a, k))),
    )

    inbox = [
        {"id": "inb_start", "payload": {"metadata": {"avibeAttempt": start_aid}}},
        {"id": "inb_acc", "payload": {"metadata": {"avibeAttempt": accepted_aid}}},
        {"id": "inb_pend", "payload": {"metadata": {"avibeAttempt": pending_aid}}},
        {"id": "inb_other", "payload": {"metadata": {"avibeAttempt": "atm_" + ("99887766" * 4)}}},
    ]
    deleted: list[str] = []

    async def delete_inbox(request):
        iid = request.match_info["inbox_id"]
        deleted.append(iid)
        inbox[:] = [item for item in inbox if item["id"] != iid]
        return web.Response(status=204)

    poll = _make_poll(
        opencode_session_id=oc_sid,
        base_session_id=session_id,
        generation_id="ocg_dead_original",
        attempt_id=start_aid,
        logical_turn_id=turn_id,
    )
    if poll_protocol is not None:
        poll.processing_indicator["opencode_protocol"] = poll_protocol
    else:
        poll.processing_indicator.pop("opencode_protocol", None)

    if server_protocol == PROTOCOL_V2:
        routes = _idle_routes(oc_sid, [_reply("msg_done", "Offline reply not delivered", 2005)], inbox=inbox)
        routes.append(("DELETE", f"/api/session/{oc_sid}/inbox/{{inbox_id}}", delete_inbox))
        async with _loopback_v2_client(routes, generation_id="ocg_replacement") as client:
            h = _build_restore_harness({oc_sid: poll}, client, monkeypatch, session_turns=turns)
            assert await h.agent.restore_active_polls() == 0
            assert set(deleted) == {"inb_start", "inb_acc", "inb_pend"}
            assert [item["id"] for item in inbox] == ["inb_other"]
            assert h.cas_deleted == [oc_sid]
            assert h.results_emitted == []
    else:
        server = _FakeV1Server("ocg_replacement", [], {"type": "idle"})
        h = _build_restore_harness({oc_sid: poll}, server, monkeypatch, session_turns=turns)
        assert await h.agent.restore_active_polls() == 0
        assert h.cas_deleted == [oc_sid]
        assert h.results_emitted == []

    assert len(interrupted_notices) == 1
    assert interrupted_notices[0][0][0] == session_id
    assert interrupted_notices[0][0][2] == turn_id
    with engine.connect() as conn:
        final_turn = delivery_store.get_turn(conn, turn_id)
        assert final_turn is not None
        assert final_turn["state"] == "terminal"
        assert final_turn["terminal_outcome"] == "failed"
        assert expected_reason in str(final_turn.get("terminal_evidence_json") or "")
    _check_unconfirmed(engine, "del_pend_steer", "pending followup", attachments)


async def test_dead_v2_inbox_delete_failure_blocks_turn_until_retry_succeeds(managers, monkeypatch):
    turns, _, engine, _, _ = managers
    session_id = "ses_fsm"
    turn_id = "turn_inb_retry"
    oc_sid = "oc_inb_retry"

    with engine.begin() as conn:
        _set_opencode_session(conn, session_id)
        _claim_start(conn, turns, session_id, turn_id, "del_inb_retry", "initial")
        start_aid = str(delivery_store.get_turn(conn, turn_id)["start_attempt_id"])

    notices: list[tuple] = []
    monkeypatch.setattr(
        turns,
        "_report_interrupted_turn",
        AsyncMock(side_effect=lambda *a, **k: notices.append((a, k))),
    )

    inbox = [{"id": "inb_1", "payload": {"metadata": {"avibeAttempt": start_aid}}}]
    fail_delete = [True]
    delete_attempts = [0]

    async def flaky_delete(request):
        delete_attempts[0] += 1
        if fail_delete[0]:
            fail_delete[0] = False
            return web.Response(status=503, text="busy")
        iid = request.match_info["inbox_id"]
        inbox[:] = [item for item in inbox if item["id"] != iid]
        return web.Response(status=204)

    routes = _idle_routes(oc_sid, [], inbox=inbox)
    routes.append(("DELETE", f"/api/session/{oc_sid}/inbox/{{inbox_id}}", flaky_delete))
    async with _loopback_v2_client(routes, generation_id="ocg_replacement") as client:
        poll = _make_poll(
            opencode_session_id=oc_sid,
            base_session_id=session_id,
            generation_id="ocg_dead_original",
            attempt_id=start_aid,
            logical_turn_id=turn_id,
        )
        poll.processing_indicator["opencode_protocol"] = PROTOCOL_V2
        h = _build_restore_harness({oc_sid: poll}, client, monkeypatch, session_turns=turns)

        assert await h.agent.restore_active_polls() == 0
        assert delete_attempts[0] == 1
        assert h.cas_deleted == []
        assert oc_sid in h.agent._polls_awaiting_restore
        assert notices == []
        assert len(inbox) == 1
        with engine.connect() as conn:
            assert delivery_store.get_turn(conn, turn_id)["state"] != "terminal"

        assert await h.agent.restore_active_polls() == 0
        assert delete_attempts[0] == 2
        assert inbox == []
        assert h.cas_deleted == [oc_sid]
        assert len(notices) == 1
        with engine.connect() as conn:
            assert delivery_store.get_turn(conn, turn_id)["state"] == "terminal"


@pytest.mark.parametrize("terminal_outcome", ["completed", "canceled"])
async def test_dead_restore_skips_interruption_notice_for_already_terminal_turn(
    managers, monkeypatch, terminal_outcome
):
    turns, _, engine, _, _ = managers
    session_id = "ses_fsm"
    turn_id = f"turn_done_{terminal_outcome}"
    oc_sid = f"oc_done_{terminal_outcome}"

    with engine.begin() as conn:
        _set_opencode_session(conn, session_id)
        _claim_start(conn, turns, session_id, turn_id, f"del_{terminal_outcome}", "already done")
        start_aid = str(delivery_store.get_turn(conn, turn_id)["start_attempt_id"])
        delivery_store.terminalize_turn(
            conn, turn_id, outcome=terminal_outcome, settled_by="terminal_result",
            evidence_kind="terminal_result", evidence={"test": True},
        )

    notices: list[tuple] = []
    monkeypatch.setattr(
        turns,
        "_report_interrupted_turn",
        AsyncMock(side_effect=lambda *a, **k: notices.append((a, k))),
    )
    delete_calls: list[str] = []

    async def delete_inbox(request):
        delete_calls.append(request.match_info["inbox_id"])
        return web.Response(status=204)

    inbox = [{"id": "inb_stale", "payload": {"metadata": {"avibeAttempt": start_aid}}}]
    routes = _idle_routes(oc_sid, [], inbox=inbox)
    routes.append(("DELETE", f"/api/session/{oc_sid}/inbox/{{inbox_id}}", delete_inbox))
    async with _loopback_v2_client(routes, generation_id="ocg_replacement") as client:
        poll = _make_poll(
            opencode_session_id=oc_sid,
            base_session_id=session_id,
            generation_id="ocg_dead_original",
            attempt_id=start_aid,
            logical_turn_id=turn_id,
        )
        poll.processing_indicator["opencode_protocol"] = PROTOCOL_V2
        h = _build_restore_harness({oc_sid: poll}, client, monkeypatch, session_turns=turns)
        assert await h.agent.restore_active_polls() == 0
        assert h.cas_deleted == [oc_sid]
        assert notices == []
        assert delete_calls == []


async def test_dead_v2_poll_persists_v2_touched_before_cleanup_and_blocks_later_v1_downgrade(monkeypatch):
    oc_sid = "oc_v2_legacy_poll"
    poll_v2 = _make_poll(
        opencode_session_id=oc_sid,
        base_session_id="ses_wb",
        generation_id="ocg_dead_v2",
        logical_turn_id="turn_v2_touch",
    )
    poll_v2.processing_indicator["opencode_protocol"] = PROTOCOL_V2

    v1_server = _FakeV1Server("ocg_v1", [], {"type": "idle"})
    h_down = _build_restore_harness({oc_sid: poll_v2}, v1_server, monkeypatch)
    assert await h_down.agent.restore_active_polls() == 0
    assert h_down.removed == []
    assert h_down.fail_turn_calls == []
    assert oc_sid in h_down.agent._polls_awaiting_restore

    routes = _idle_routes(oc_sid, [])
    async with _loopback_v2_client(routes, generation_id="ocg_v2_new") as client:
        h_v2 = _build_restore_harness({oc_sid: poll_v2}, client, monkeypatch)
        assert await h_v2.agent.restore_active_polls() == 0
        assert h_v2.cas_deleted == [oc_sid]
        assert is_session_v2_touched(h_v2.sessions, "ses_wb", oc_sid) is True

        poll_later = _make_poll(
            opencode_session_id=oc_sid,
            base_session_id="ses_wb",
            generation_id="ocg_dead_later",
            logical_turn_id="turn_later",
        )
        polls_later = {oc_sid: poll_later}
        h_later = _build_restore_harness(polls_later, _FakeV1Server("ocg_v1_2", [], {"type": "idle"}), monkeypatch)
        h_later.markers.update(h_v2.markers)
        assert await h_later.agent.restore_active_polls() == 0
        assert h_later.removed == []
        assert h_later.fail_turn_calls == []
        assert oc_sid in h_later.agent._polls_awaiting_restore


async def test_dead_restore_offline_im_notice_delivers_on_transport_ready(managers, monkeypatch):
    turns, _, engine, _, _ = managers
    session_id = "ses_fsm"
    turn_id = "turn_im_offline"
    oc_sid = "oc_im_offline"

    with engine.begin() as conn:
        _set_opencode_session(conn, session_id)
        _claim_start(conn, turns, session_id, turn_id, "del_im_offline", "im task")
        start_aid = str(delivery_store.get_turn(conn, turn_id)["start_attempt_id"])

    im_ctx = MessageContext(user_id="u1", channel_id="C1", thread_id="T1", platform="slack")
    monkeypatch.setattr(turns, "_delivery_context", lambda _sid: im_ctx)
    transport_ready = {"slack": False}
    monkeypatch.setattr(turns, "_transport_can_deliver", lambda plat: transport_ready.get(plat, True))
    delivered: list[tuple] = []

    async def _fake_emit(ctx, sid, origin_id, tid, backend, **_kw):
        delivered.append((ctx.platform, sid, tid, backend))
        return True

    monkeypatch.setattr(turns, "_emit_turn_interruption_notice", _fake_emit)

    routes = _idle_routes(oc_sid, [])
    async with _loopback_v2_client(routes, generation_id="ocg_replacement") as client:
        poll = _make_poll(
            opencode_session_id=oc_sid,
            base_session_id=session_id,
            generation_id="ocg_dead_original",
            attempt_id=start_aid,
            logical_turn_id=turn_id,
        )
        poll.processing_indicator["opencode_protocol"] = PROTOCOL_V2
        h = _build_restore_harness({oc_sid: poll}, client, monkeypatch, session_turns=turns)
        assert await h.agent.restore_active_polls() == 0
        assert h.cas_deleted == [oc_sid]
        assert delivered == []

        transport_ready["slack"] = True
        await turns.notify_transport_ready("slack")
        assert delivered == [("slack", session_id, turn_id, "opencode")]

# Stop, concurrent input and reply ordering


def test_force_stop_rebind_refuses_idle_replacement_without_execution_evidence(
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
        routes = _idle_routes("oc_rebind", [])
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id="oc_rebind",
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


def test_explicit_stop_serializes_with_initial_prompt_async_both_ways() -> None:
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


def test_stop_rechecks_steering_owner_after_abort_handoff_preserving_natural_result() -> None:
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


def test_stalled_poll_read_does_not_hold_state_lock_and_v2_control_calls_bounded() -> None:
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


def test_steering_publication_fenced_against_inflight_stop_prevents_racing_steer() -> None:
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


def test_stop_revalidates_poll_ownership_and_preserves_successor_poll() -> None:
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
            get_poll_calls = 0

            def _get_poll(sid: str) -> Any:
                nonlocal get_poll_calls
                get_poll_calls += 1
                if case == "successor_poll_replaced_lookup_error" and get_poll_calls >= 2:
                    raise RuntimeError("transient sqlite lock")
                return stored_polls.get(sid)

            agent.sessions.get_active_poll = _get_poll
            agent.sessions.remove_active_poll = lambda sid, **_: (removed_polls.append(sid), stored_polls.pop(sid, None))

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
                    assert stored_polls.get(oc_sid) is successor_poll
                elif case == "stopped_turn_normal_cleanup":
                    assert inactive_calls == []
                    assert removed_polls == []
                else:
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
def test_stale_idle_snapshot_discarded_after_concurrent_steer_both_ack_and_timeout(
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
                from modules.agents.opencode.poll_loop import restored_context_from_poll_info

                h.agent.controller.session_turns = turns
                turns.controller._session_id_from_context = lambda _ctx: base_sid
                start_task = turns.schedule_native_start(
                    restored_context_from_poll_info(poll),
                    backend="opencode",
                    runtime_key=f"{base_sid}:/tmp",
                    runtime_turn_id=oc_sid,
                )
                if start_task is not None:
                    await start_task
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


def test_legacy_wrapped_id_repair_rebind_stop_aborts_final_session() -> None:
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


# Storage failure isolation and event-loop responsiveness


def test_read_turn_status_runs_schema_check_off_event_loop(monkeypatch) -> None:
    """A slow schema check must not stall other turns; restore fakes skip this read."""
    import threading
    import time

    main_thread = threading.current_thread()
    schema_threads: list[threading.Thread] = []
    ticks = 0

    def _slow_schema_check() -> bool:
        schema_threads.append(threading.current_thread())
        time.sleep(0.12)
        return False

    from core.session_turns import SessionTurnManager

    turns = SessionTurnManager()
    monkeypatch.setattr(turns, "_durable_schema_available", _slow_schema_check)

    async def _run() -> None:
        nonlocal ticks

        async def _ticker() -> None:
            nonlocal ticks
            for _ in range(4):
                await asyncio.sleep(0.02)
                ticks += 1

        read_task = asyncio.create_task(turns.read_turn_status_async("turn_slow_1"))
        tick_task = asyncio.create_task(_ticker())
        result, _ = await asyncio.gather(read_task, tick_task)
        assert result is None

    asyncio.run(_run())
    assert len(schema_threads) == 1
    assert schema_threads[0] is not main_thread
    assert ticks == 4


def test_restore_nonblocking_under_sqlite_write_contention_and_preserves_poll_on_error(
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3
    import threading
    import time

    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id = "turn_contend_1"

    with engine.begin() as conn:
        _set_opencode_session(conn, session_id)
        _claim_start(conn, session_turns, session_id, turn_id, "del_contend_1", "run task")
        attempt = delivery_store.get_turn(conn, turn_id)["start_attempt_id"]

    async def _run() -> None:
        routes = _idle_routes("oc_contend", [_start_message("run task")])
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id="oc_contend",
                base_session_id=session_id,
                generation_id="ocg_dead_original",
                attempt_id=attempt,
                logical_turn_id=turn_id,
            )
            poll.processing_indicator["opencode_protocol"] = PROTOCOL_V2
            h = _build_restore_harness({"oc_contend": poll}, client, monkeypatch, session_turns=session_turns)
            monkeypatch.setattr(session_turns, "_report_interrupted_turn", AsyncMock())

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

            orig_fail = session_turns.fail_restored_backend_turn_async

            async def _contend_then_fail(*args: Any, **kwargs: Any) -> bool:
                locker = threading.Thread(target=_hold_write_lock, daemon=True)
                locker.start()
                locker_holder.append(locker)
                assert lock_held.wait(timeout=2.0)
                loop = asyncio.get_running_loop()
                started = time.monotonic()
                loop.call_later(0.02, lambda: tick_ms.append((time.monotonic() - started) * 1000.0))
                return await orig_fail(*args, **kwargs)

            monkeypatch.setattr(session_turns, "fail_restored_backend_turn_async", _contend_then_fail)

            restored = await h.agent.restore_active_polls()
            for t in locker_holder:
                await asyncio.to_thread(t.join, timeout=2.0)

            assert restored == 0
            assert len(tick_ms) == 1
            assert tick_ms[0] < 200.0, f"controller loop stalled for {tick_ms[0]:.1f}ms under SQLite contention"
            assert h.cas_deleted == ["oc_contend"]

            with engine.connect() as conn:
                final_turn = delivery_store.get_turn(conn, turn_id)
            assert final_turn is not None
            assert final_turn["state"] == "terminal"
            assert final_turn["terminal_outcome"] == "failed"

            # Error path: if fail_restored_backend_turn_async raises, preserve poll instead of dropping it.
            poll_err = _make_poll(
                opencode_session_id="oc_contend",
                base_session_id=session_id,
                logical_turn_id="turn_fail_err",
            )
            poll_err.processing_indicator["opencode_protocol"] = PROTOCOL_V2
            h_err = _build_restore_harness({"oc_contend": poll_err}, client, monkeypatch)
            h_err.agent.controller.session_turns.fail_restored_backend_turn_async = AsyncMock(
                side_effect=RuntimeError("durable terminal completion is unresolved")
            )

            assert await h_err.agent.restore_active_polls() == 0
            assert h_err.removed == []
            assert h_err.agent._polls_awaiting_restore == {"oc_contend"}

    asyncio.run(_run())


def test_dead_restore_remove_active_poll_runs_off_event_loop_and_lands_on_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import time

    main_thread = threading.current_thread()

    async def _run() -> None:
        routes = _idle_routes("oc_del", [_start_message("run task")])
        async with _loopback_v2_client(routes, generation_id="ocg_fresh_replacement") as client:
            poll = _make_poll(
                opencode_session_id="oc_del",
                logical_turn_id="turn_del_interrupted",
            )
            poll.processing_indicator["opencode_protocol"] = PROTOCOL_V2
            polls = {"oc_del": poll}
            h = _build_restore_harness(polls, client, monkeypatch)

            remove_threads: list[threading.Thread] = []
            delete_started = threading.Event()
            delete_finished = threading.Event()
            orig_remove = h.sessions.remove_active_poll_if_owner

            def _slow_remove(sid: str, expected_owner) -> bool:
                remove_threads.append(threading.current_thread())
                delete_started.set()
                time.sleep(0.15)
                result = orig_remove(sid, expected_owner)
                delete_finished.set()
                return result

            h.sessions.remove_active_poll_if_owner = _slow_remove  # type: ignore[method-assign]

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
            assert h.cas_deleted == ["oc_del"]

            delete_started.clear()
            delete_finished.clear()
            original_bare_remove = h.sessions.remove_active_poll

            def slow_bare_remove(sid):
                delete_started.set()
                time.sleep(0.15)
                original_bare_remove(sid)
                delete_finished.set()

            h.sessions.remove_active_poll = slow_bare_remove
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


def test_restore_contains_transient_sqlite_errors_per_poll_and_processes_remaining_batch(
    managers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_turns, _other, engine, _engine_b, _starts = managers
    session_id = "ses_fsm"
    turn_id_a = "turn_sql_a"
    oc_sid_a = "oc_sql_a"
    oc_sid_b = "oc_sql_b"

    with engine.begin() as conn:
        _set_opencode_session(conn, session_id)
        _claim_start(conn, session_turns, session_id, turn_id_a, "del_sql_a", "initial task")
        start_aid_a = str(delivery_store.get_turn(conn, turn_id_a)["start_attempt_id"])

    notices: list[tuple] = []
    monkeypatch.setattr(
        session_turns,
        "_report_interrupted_turn",
        AsyncMock(side_effect=lambda *a, **k: notices.append((a, k))),
    )

    async def _run() -> None:
        async def _empty_inbox(_req: web.Request) -> web.Response:
            return web.json_response({"data": []})

        async def _empty_active(_req: web.Request) -> web.Response:
            return web.json_response({"data": {}})

        routes = [
            ("GET", f"/api/session/{oc_sid_a}/inbox", _empty_inbox),
            ("GET", f"/api/session/{oc_sid_b}/inbox", _empty_inbox),
            ("GET", "/api/session/active", _empty_active),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_v2_sql") as client:
            poll_a = _make_poll(
                opencode_session_id=oc_sid_a,
                base_session_id=session_id,
                generation_id="ocg_dead_sql",
                attempt_id=start_aid_a,
                logical_turn_id=turn_id_a,
            )
            poll_a.processing_indicator["opencode_protocol"] = PROTOCOL_V2
            poll_b = _make_poll(
                opencode_session_id=oc_sid_b,
                base_session_id="ses_other_b",
                generation_id="ocg_dead_sql",
                attempt_id="",
                logical_turn_id="",
            )
            poll_b.processing_indicator["opencode_protocol"] = PROTOCOL_V2
            h = _build_restore_harness({oc_sid_a: poll_a, oc_sid_b: poll_b}, client, monkeypatch, session_turns=session_turns)

            fail_once = [True]
            orig_read = session_turns.read_turn_status_async

            async def _flaky_read(tid: str) -> Any:
                if tid == turn_id_a and fail_once[0]:
                    fail_once[0] = False
                    raise RuntimeError("sqlite busy on restore status read")
                return await orig_read(tid)

            monkeypatch.setattr(session_turns, "read_turn_status_async", _flaky_read)

            assert await h.agent.restore_active_polls() == 0
            assert oc_sid_a in h.agent._polls_awaiting_restore
            assert oc_sid_a not in h.cas_deleted
            assert oc_sid_b in h.cas_deleted
            assert len(h.failures_emitted) == 1

            assert await h.agent.restore_active_polls() == 0
            assert oc_sid_a in h.cas_deleted
            assert len(notices) == 1

    asyncio.run(_run())


@pytest.mark.parametrize("successor", [False, True])
def test_terminal_delete_failure_retries_only_cleanup(monkeypatch, successor):
    import sqlite3

    async def _run():
        polls = {
            sid: _make_poll(opencode_session_id=sid, base_session_id=sid, attempt_id="", logical_turn_id="")
            for sid in ("oc_first", "oc_second")
        }
        for p in polls.values():
            p.processing_indicator["opencode_protocol"] = PROTOCOL_V2
        async def _empty_inbox(_req: web.Request) -> web.Response:
            return web.json_response({"data": []})

        async def _empty_active(_req: web.Request) -> web.Response:
            return web.json_response({"data": {}})

        routes = [
            ("GET", "/api/session/{sid}/inbox", _empty_inbox),
            ("GET", "/api/session/active", _empty_active),
        ]
        async with _loopback_v2_client(routes, generation_id="ocg_replacement") as client:
            h = _build_restore_harness(polls, client, monkeypatch)
            release = AsyncMock(wraps=h.agent._release_binding)
            h.agent._release_binding = release
            remove = h.sessions.remove_active_poll_if_owner
            failed = False

            def flaky_delete(sid, expected_owner):
                nonlocal failed
                if sid == "oc_first" and not failed:
                    failed = True
                    raise sqlite3.OperationalError("database is locked")
                return remove(sid, expected_owner)

            h.sessions.remove_active_poll_if_owner = flaky_delete
            await h.agent.restore_active_polls()
            assert h.cas_deleted == ["oc_second"]
            assert "oc_first" in h.agent._polls_awaiting_restore
            assert release.await_count == 2
            if successor:
                original_get = h.sessions.get_active_poll

                def replace_on_recheck(sid):
                    polls[sid] = _make_poll(
                        opencode_session_id=sid,
                        base_session_id=sid,
                        generation_id="ocg_new",
                        logical_turn_id="turn_new",
                    )
                    return original_get(sid)

                h.sessions.get_active_poll = replace_on_recheck
            await h.agent.restore_active_polls()
            assert h.cas_deleted == (["oc_second"] if successor else ["oc_second", "oc_first"])
            if successor:
                assert polls["oc_first"].processing_indicator["opencode_generation_id"] == "ocg_new"
            assert release.await_count == 2
            assert len(h.failures_emitted) == 2

    asyncio.run(_run())


# Native response validation and tool events


@pytest.mark.parametrize("method,path,status,payload", [
    pytest.param("list_pending_inbox_items", "sid/inbox", 202, {"data": []}, id="inbox-not-ready"),
    pytest.param("list_pending_inbox_items", "sid/inbox", 204, None, id="inbox-empty-body"),
    pytest.param("list_pending_inbox_items", "sid/inbox", 404, {"error": "nf"}, id="inbox-not-found"),
    pytest.param("list_pending_inbox_items", "sid/inbox", 200, {"data": [{}]}, id="missing-inbox-id"),
    pytest.param("find_pending_attempt", "sid/inbox", 204, None, id="attempt-empty-body"),
    pytest.param("find_pending_attempt", "sid/inbox", 404, {"error": "nf"}, id="attempt-not-found"),
    pytest.param("list_messages", "sid/message", 202, {"data": []}, id="history-not-ready"),
    pytest.param("list_messages", "sid/message", 204, None, id="history-empty-body"),
    pytest.param("list_messages", "sid/message", 200, {"data": [{"type": "user"}]}, id="missing-message-id"),
    pytest.param("list_messages", "sid/message", 200, {"data": [], "cursor": "bad"}, id="invalid-cursor"),
    pytest.param("list_messages", "sid/message", 200, {"data": [], "cursor": {"next": 3}}, id="invalid-next"),
    pytest.param("list_messages", "sid/message", 200, {"data": [], "cursor": {"next": "again"}}, id="repeated-cursor"),
    pytest.param("get_session_status", "active", 202, {"data": {}}, id="status-not-ready"),
    pytest.param("get_session_status", "active", 200, {}, id="missing-status"),
    pytest.param("get_session_status", "active", 200, {"data": []}, id="invalid-status-map"),
    pytest.param("get_session_status", "active", 200, {"data": {"sid": "bad"}}, id="invalid-status"),
    pytest.param("get_session_status", "active", 200, {"data": {"sid": {"type": "other"}}}, id="unknown-state"),
    pytest.param("get_session_status", "active", 200, {"data": {"other_sid": "bad"}}, id="invalid-peer-status"),
    pytest.param("get_session_status", "active", 200, {"data": {"other_sid": {"type": "weird"}}}, id="unknown-peer-state"),
])
async def test_inconclusive_native_read_is_not_evidence_of_absence(method, path, status, payload):
    """Invalid responses must not cause replay or early completion. Verify the intended endpoint was hit."""
    calls = []

    async def respond(request):
        calls.append(request.query.get("cursor"))
        if payload is None:
            return web.Response(status=status, text="")
        return web.json_response(payload, status=status)

    routes = [("GET", f"/api/session/{path}", respond)]
    async with _loopback_v2_client(routes, generation_id="ocg_read") as client:
        args = (ATTEMPT_ID,) if method == "find_pending_attempt" else ()
        with pytest.raises(RuntimeError):
            await getattr(client, method)("sid", "/tmp", *args)
        assert calls
        if payload and payload.get("cursor") == {"next": "again"}:
            assert "again" in calls


@pytest.mark.parametrize("active,expected", [({}, None), ({"sid": {"type": "running"}}, {"type": "busy"})])
async def test_native_status_distinguishes_idle_from_running(active, expected):
    async def status(_request):
        return web.json_response({"data": active})

    async with _loopback_v2_client([("GET", "/api/session/active", status)], generation_id="ocg_status") as client:
        assert await client.get_session_status("sid", "/tmp") == expected


def test_inbox_id_validation_rejects_missing_and_unsafe_path_segments() -> None:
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


async def test_accepted_prompt_does_not_retry_on_non_json_response():
    """A successful status acknowledges the steer even if the body cannot be decoded."""
    posts = []

    async def accept(request):
        posts.append(request.path)
        return web.Response(status=202, body=b"\xff\xfeaccepted-non-utf8", content_type="application/octet-stream")

    path = "/api/session/ses_1/prompt"
    async with _loopback_v2_client([("POST", path, accept)], generation_id="ocg_prompt") as client:
        client.ensure_plugin_ready = AsyncMock()
        result = await client.prompt_async("ses_1", "/tmp", "steer text", attempt_id=ATTEMPT_ID, is_steer=True)
        assert result is None
        assert posts == [path]


def test_normalize_v2_parts_maps_name_to_tool_and_preserves_existing_tool() -> None:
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


def test_v2_tool_name_flows_through_live_restored_poll_and_question_guard(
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
        _reply("msg_final", "all done", 2002),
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
                },
                {
                    "type": "tool",
                    "id": "call_streaming",
                    "name": "shell",
                    "state": {
                        "status": "running",
                        "input": '{"command":"git push origin fea',
                    },
                },
            ],
        },
    ]

    async def _run() -> None:
        routes = _idle_routes("oc_tool", rows_desc)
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


@pytest.mark.parametrize("accepted_start", [True, False], ids=["accepted", "unresolved-start"])
async def test_retired_idle_v2_owner_cannot_execute_queued_attempts_in_successor(
    managers, monkeypatch, tmp_path, accepted_start,
):
    """MESSAGE-DELIVERY-354: native idle does not prove an empty V2 inbox."""
    from config.v2_sessions import SessionsStore
    from modules.sessions_facade import SessionsFacade

    turns, _, engine, _, _ = managers
    sid, turn_id, native_id = "ses_fsm", "turn-retirement-inbox", "oc-retirement-inbox"
    generation_id = "generation-observed"
    steer_id = "atm_" + "cd" * 16
    with engine.begin() as conn:
        _set_opencode_session(conn, sid)
        _claim_start(conn, turns, sid, turn_id, "del-old", "old request")
        claimed = delivery_store.get_turn(conn, turn_id)
        start_id = str(claimed["start_attempt_id"])
        if accepted_start:
            assert delivery_store.bind_native_start(
                conn, turn_id, expected_version=int(claimed["version"]),
                runtime_key=native_id, runtime_turn_id=f"opencode:{native_id}:generation-expected",
                native_turn_id=f"opencode:{native_id}:generation-expected",
            )
            delivery_store.materialize_start_acceptance(conn, turn_id=turn_id, evidence={"kind": "native_start"})
            _insert_steer(
                conn, sid, turn_id, "del-old-steer", "old steer", attempt_id=steer_id,
                native_turn=f"opencode:{native_id}:{generation_id}", state="steering",
            )
        delivery_store.insert_delivery(
            conn, delivery_id="del-next", session_id=sid, priority="p3", state="queued",
            snapshot=_human_message(sid, "new request", None), dispatch_text="new request",
        )
    SQLiteTurnResumeCheckpointStore(engine).upsert({
        "turn_id": turn_id, "session_id": sid, "backend": "opencode",
        "native_session_id": native_id, "native_generation_id": "generation-expected",
        "native_turn_id": f"opencode:{native_id}:generation-expected", "effects": [],
        "native_protocol": PROTOCOL_V2,
    })
    poll = _make_poll(
        opencode_session_id=native_id, base_session_id=sid, generation_id=generation_id,
        attempt_id=start_id, logical_turn_id=turn_id,
    )
    poll.processing_indicator["opencode_protocol"] = PROTOCOL_V2
    inbox = [
        {"id": "inb-start", "payload": {"metadata": {"avibeAttempt": start_id}}},
    ]
    if accepted_start:
        inbox.append({"id": "inb-steer", "payload": {"metadata": {"avibeAttempt": steer_id}}})
    initial_inbox_ids = [item["id"] for item in inbox]
    events = []
    executions = []
    dispatched = asyncio.Event()

    async def list_inbox(_request):
        events.append(("list", [item["id"] for item in inbox]))
        return web.json_response({"data": inbox})

    async def delete_inbox(request):
        iid = request.match_info["inbox_id"]
        events.append(("cancel", iid))
        inbox[:] = [item for item in inbox if item["id"] != iid]
        return web.Response(status=204)

    async def prompt(request):
        body = await request.json()
        # The shared native inbox is drained when the next prompt wakes the
        # session, including any old attempts the controller failed to cancel.
        executions.extend(item["payload"]["metadata"]["avibeAttempt"] for item in inbox)
        inbox.clear()
        executions.append(body["text"])
        events.append(("prompt", body["text"]))
        dispatched.set()
        return web.Response(status=202)

    routes = _idle_routes(native_id, [], inbox_handler=list_inbox)
    routes.extend([
        ("DELETE", f"/api/session/{native_id}/inbox/{{inbox_id}}", delete_inbox),
        ("POST", f"/api/session/{native_id}/prompt", prompt),
    ])
    store = SessionsStore(tmp_path / "retirement-sessions.json")
    try:
        store.add_active_poll(poll)
        async with _loopback_v2_client(routes, generation_id=generation_id) as client:
            client.ensure_plugin_ready = AsyncMock()
            client._prepare_turn_controls = AsyncMock()
            h = _build_restore_harness({}, client, monkeypatch, session_turns=turns)
            h.agent.sessions = SessionsFacade(store)
            client.active_run_sessions.add(native_id)
            turns.controller.agent_service.agents["opencode"] = h.agent
            turns._report_interrupted_turn = AsyncMock()
            turns.RESTART_OWNER_PASSIVE_DELAYS = (0.001,)
            turns._restart_retirement_foreign_records = lambda: []
            gate = turns._gate_opencode_restart_poll({
                "logical_turn_id": turn_id, "native_session_id": native_id,
                "generation_id": generation_id, "base_session_id": sid,
                "working_path": poll.working_path, "poll_owner": h.agent._poll_owner(poll),
                "start_attempt_id": start_id, "native_protocol": PROTOCOL_V2,
            })
            assert gate["action"] == "fenced"

            async def run_successor(_sid, context, text, **kwargs):
                assert kwargs["logical_turn_id"] != turn_id
                await client.prompt_async(
                    native_id, poll.working_path, text,
                    attempt_id=context.platform_specific.get("delivery_start_attempt_id"),
                )

            turns._run = run_successor
            await asyncio.wait_for(turns._run_restart_retirement(turn_id), timeout=5)
            await asyncio.wait_for(dispatched.wait(), timeout=5)
            assert executions == ["new request"]
            assert events[0] == ("list", initial_inbox_ids)
            end = 1 + len(initial_inbox_ids)
            assert set(events[1:end]) == {("cancel", iid) for iid in initial_inbox_ids}
            assert events[end:] == [("list", []), ("prompt", "new request")]
            assert store.get_active_poll(native_id) is None
            with engine.connect() as conn:
                assert delivery_store.get_turn(conn, turn_id)["state"] == "terminal"
                assert delivery_store.get_delivery(conn, "del-next")["turn_id"] != turn_id
    finally:
        store.close()
