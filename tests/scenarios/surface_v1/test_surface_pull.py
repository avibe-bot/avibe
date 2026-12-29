"""SURFACE-PULL: explicit frames own receipts; only the adapter observes work.

These boundary tests replace the missing pull protocol on the PR1a baseline.
Handler tests inject storage failures; socket scenarios exercise real admission,
Turn management, publication and recipient authorization through raw frames.
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from websockets.exceptions import ConnectionClosed

from core import surface_v1 as wire
from storage.db import get_cached_sqlite_engine
from storage.models import device_surface_requests, messages
from tests.scenarios.surface_v1.test_surface_v1_scenarios import (
    _open, _recv, _register, _send, _socket, surface_runtime,  # noqa: F401
)
from tests.test_internal_server import _bind_test_native_start


@pytest.fixture
async def launch_turns():
    """Model the backend launcher: start work and return, as SessionTurnManager expects."""
    tasks = []
    def install(runtime, work):
        async def launch(*args, **kwargs):
            tasks.append(asyncio.create_task(work(*args, **kwargs)))
            await asyncio.sleep(0)
        runtime.controller.session_turns._run = launch
    yield install
    for task in tasks:
        if not task.done():
            task.cancel()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for result in results:
        if isinstance(result, Exception):
            raise result


def state(**changes):
    return {"request_id": "r1", "delivery_id": "d1", "state": "accepted", "turn_id": "t1",
            "stream_request_id": "r1", "dispatch_pending": False, "completed": False,
            "outcome": None, "reason": None, **changes}


def conversation(monkeypatch, *, terminal=False):
    from core.handlers.surface_text import TextConversation
    from storage import surface_text as store
    connection = SimpleNamespace(link=SimpleNamespace(bot="main"))
    monkeypatch.setattr(store, "lifecycle", lambda *_: state(completed=terminal))
    monkeypatch.setattr(store, "output_page", lambda *_: {
        "outputs": [], "outputs_complete": True, "after": 0, "lifecycle": state(completed=terminal),
    })
    monkeypatch.setattr(store, "presentation", lambda *_: "Partner")
    return TextConversation(connection, AsyncMock(), "Partner")


@pytest.mark.parametrize("code,status,retryable", [
    ("invalid_text", 422, False), ("invalid_payload", 422, False),
    ("request_conflict", 409, False), ("request_not_found", 404, False),
    ("surface_busy", 429, True), ("surface_registry_unavailable", 503, True),
])
async def test_frame_errors(surface_runtime, monkeypatch, code, status, retryable):
    """SURFACE-PULL-004: valid IDs always correlate even when storage/admission cannot complete."""
    from storage import surface_text as store
    def fail(*_):
        raise wire.SurfaceError(code, status)
    monkeypatch.setattr(store, "lifecycle", fail)
    bearer, _ = await _register(surface_runtime)
    async with _socket(surface_runtime, bearer) as socket:
        await _open(socket)
        await _send(socket, {"type": "request.status", "request_id": "r1"})
        assert await _recv(socket) == {"type": "request.error", "request_id": "r1", "code": code,
                                       "retryable": retryable}
        await _send(socket, {"type": "heartbeat"})
        assert await _recv(socket) == {"type": "heartbeat"}


@pytest.mark.parametrize("terminal", [False, True])
async def test_projection_failure(monkeypatch, terminal):
    from storage import surface_text as store
    handler = conversation(monkeypatch, terminal=terminal)
    def fail(*_):
        raise wire.SurfaceError("surface_registry_unavailable", 503)
    monkeypatch.setattr(store, "output_page", fail)
    result = await handler.frame({"type": "request.status", "request_id": "r1"})
    assert result["completed"] is terminal
    assert result["delivery_id"] == "d1" and result["outputs_complete"] is False
    assert result["outputs_error"] == "surface_registry_unavailable" and result["retryable"] is True
    invalid = await handler.frame({"type": "request.status", "request_id": "r1", "outputs_cursor": "unknown"})
    assert invalid["outputs_error"] == "invalid_output_cursor" and invalid["retryable"] is False


@pytest.mark.parametrize("persistent", [False, True])
async def test_context_race(monkeypatch, persistent):
    from storage import surface_text as store
    handler = conversation(monkeypatch)
    calls = []
    def page(*_):
        calls.append(1)
        if persistent or len(calls) == 1:
            raise wire.SurfaceError("output_context_changed", 409)
        return {"outputs": [], "outputs_complete": True, "after": 0, "lifecycle": state()}
    monkeypatch.setattr(store, "output_page", page)
    receipt = await handler.frame({"type": "request.status", "request_id": "r1"})
    assert "outputs_error" not in receipt and "outputs_cursor" not in receipt
    assert receipt["outputs_complete"] is (not persistent)
    assert len(calls) == 2


async def test_auth_close(surface_runtime, monkeypatch):
    from storage import surface_text as store
    def fail(*_):
        raise wire.SurfaceError("surface_unauthorized", 401)
    monkeypatch.setattr(store, "lifecycle", fail)
    bearer, _ = await _register(surface_runtime)
    async with _socket(surface_runtime, bearer) as socket:
        await _open(socket)
        await _send(socket, {"type": "request.status", "request_id": "r1"})
        with pytest.raises(ConnectionClosed) as error:
            await socket.recv()
        assert error.value.rcvd.code == 1008


async def test_sentences_and_presentation(monkeypatch):
    from storage import surface_text as store
    handler = conversation(monkeypatch)
    monkeypatch.setattr(store, "output_page", lambda *_: {
        "outputs": [{"output_id": "m1", "request_id": "r1", "text": "@<bot:main> 🎧! Hello。 Tail"}],
        "outputs_complete": True, "after": 1, "lifecycle": state(),
    })
    first = (await handler.frame({"type": "request.status", "request_id": "r1"}))["outputs"][0]
    assert first["text"] == "Partner 🎧! Hello。 Tail"
    assert [s["text"] for s in first["sentences"]] == ["Partner 🎧!", "Hello。", "Tail"]
    assert first["sentences"][0]["end"] == 10
    for i, span in enumerate(first["sentences"]):
        assert span["sentence_index"] == i and first["text"][span["start"]:span["end"]] == span["text"]
    monkeypatch.setattr(store, "presentation", lambda *_: "Renamed")
    second = (await handler.frame({"type": "request.status", "request_id": "r1"}))["outputs"][0]
    assert second["revision"] != first["revision"] and second["text"].startswith("Renamed")
    monkeypatch.setattr(store, "presentation", lambda *_: None)
    assert (await handler.frame({"type": "request.status", "request_id": "r1"}))["outputs"][0] == first
    handler.display_name = None
    receipt = await handler.frame({"type": "request.status", "request_id": "r1"})
    assert receipt["outputs_error"] == "presentation_unavailable" and receipt["delivery_id"] == "d1"


async def test_exact_retry(surface_runtime):
    from storage import device_surface_registry as registry, surface_text as store
    from core.handlers.surface_text import TextConversation
    bearer, _ = await _register(surface_runtime)
    link = registry.authenticate(bearer)
    dispatch = AsyncMock(side_effect=[RuntimeError("private details"), None])
    handler = TextConversation(SimpleNamespace(link=link), dispatch, "Partner")
    frame = {"type": "input.text", "request_id": "r1", "text": "Hello"}
    first = await handler.frame(frame)
    assert first["dispatch_pending"] and first["retryable"]
    second = await handler.frame(frame)
    assert second["duplicate"] and first["delivery_id"] == second["delivery_id"]
    assert dispatch.await_count == 2
    with pytest.raises(wire.SurfaceError, match="request_conflict"):
        await handler.frame({**frame, "text": "Changed"})
    with get_cached_sqlite_engine().connect() as conn:
        assert len(conn.execute(select(device_surface_requests)).all()) == 1
    assert store.lifecycle(link, "r1")["delivery_id"] == first["delivery_id"]


async def test_status_read_only(surface_runtime, monkeypatch):
    from storage import device_surface_registry as registry, surface_text as store
    from core.handlers.surface_text import TextConversation
    bearer, _ = await _register(surface_runtime)
    link = registry.authenticate(bearer)
    store.reserve(link, "r1", "Hello")
    def write_forbidden(*_, **__):
        raise AssertionError("status attempted to acquire the writer")
    monkeypatch.setattr(registry, "request_transaction", write_forbidden)
    dispatch = AsyncMock()
    handler = TextConversation(SimpleNamespace(link=link), dispatch, "Partner")
    for _ in range(3):
        assert (await handler.frame({"type": "request.status", "request_id": "r1"}))["dispatch_pending"]
    dispatch.assert_not_called()
    assert not any(isinstance(v, asyncio.Task) for v in vars(handler).values())
    assert not hasattr(handler, "following")


async def _poll(socket, rid, *, terminal=False):
    async with asyncio.timeout(8):
        while True:
            await _send(socket, {"type": "request.status", "request_id": rid})
            receipt = await _recv(socket)
            assert receipt["type"] == "request.status"
            if receipt["completed"] if terminal else receipt.get("turn_id"):
                return receipt
            await asyncio.sleep(.02)


async def test_real_delivery_steer_and_silence(launch_turns, surface_runtime):
    """SURFACE-PULL-001: real input/steer and Web output without server push."""
    from core.message_mirror import persist_agent_message_async
    from core.services.agent_steering import SteerOutcome, result as steer_result
    runtime = surface_runtime
    bearer, _ = await _register(runtime)
    engine = get_cached_sqlite_engine()
    began, finish = asyncio.Event(), asyncio.Event()
    async def run(_sid, context, text, **_):
        _bind_test_native_start(engine, context)
        began.set()
        await finish.wait()
        await persist_agent_message_async(context, "result", "Hello 🎧. Ready.",
                                          metadata={"turn_id": context.platform_specific["turn_token"]}, final_reply=True)
        runtime.controller.session_turns._terminalize_durable_turn(
            context.platform_specific["turn_token"], "completed", settled_by="terminal_result", evidence_kind="test_terminal")
    launch_turns(runtime, run)
    runtime.controller.session_turns._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    try:
        async with _socket(runtime, bearer) as socket:
            assert "input.text" in (await _open(socket))["manifest"]["capabilities"]
            await _send(socket, {"type": "input.text", "request_id": "first", "text": "Hello"})
            accepted = await _recv(socket)
            assert accepted["type"] == "input.accepted"
            await asyncio.wait_for(began.wait(), 5)
            first = await _poll(socket, "first")
            await _send(socket, {"type": "input.text", "request_id": "later", "text": "And another thing"})
            assert (await _recv(socket))["type"] == "input.accepted"
            later = await _poll(socket, "later")
            assert later["turn_id"] == first["turn_id"] and later["stream_request_id"] == "first"
            finish.set()
            await asyncio.sleep(.3)
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(socket.recv(), .1)
            receipt = await _poll(socket, "first", terminal=True)
            assert receipt["outputs"][0]["text"] == "Hello 🎧. Ready."
            assert (await _poll(socket, "later", terminal=True))["outputs"] == []
            with engine.connect() as conn:
                assert conn.scalar(select(messages.c.id).where(messages.c.content_text == "Hello 🎧. Ready."))
    finally:
        finish.set()


async def test_pagination_and_isolation(launch_turns, surface_runtime):
    """SURFACE-PULL-005: authorized pages cross transports without an aggregate cap."""
    from storage import surface_text as store, messages_service
    from storage import message_deliveries as deliveries
    runtime = surface_runtime
    bearer, _ = await _register(runtime)
    engine = get_cached_sqlite_engine()
    finish = asyncio.Event()
    async def run(_sid, context, text, **_):
        _bind_test_native_start(engine, context)
        await finish.wait()
    launch_turns(runtime, run)
    try:
        async with _socket(runtime, bearer) as socket:
            await _open(socket)
            await _send(socket, {"type": "input.text", "request_id": "r1", "text": "Hello"})
            await _recv(socket)
            active = await _poll(socket, "r1")
            tid = active["turn_id"]
            with engine.begin() as conn:
                parent = deliveries.get_delivery(conn, active["delivery_id"])["message_id"]
                for i in range(70):
                    messages_service.append(conn, scope_id=None, session_id="ses_main", platform="avibe",
                        author="agent", source="agent", message_type="result", text=("Allowed. "*6000 if i == 0 else f"Allowed {i}. " + "x"*1000),
                        content={"kind": "result"}, metadata={"turn_id": tid, "answer_to": parent})
                    messages_service.append(conn, scope_id=None, session_id="ses_main", platform="avibe",
                        author="agent", source="agent", message_type="result", text="Foreign secret.",
                        content={"kind": "result"}, metadata={"turn_id": tid, "answer_to": "foreign"})
            frame = {"type": "request.status", "request_id": "r1"}
            rows = []
            while True:
                await _send(socket, frame)
                receipt = await _recv(socket)
                assert 0 < len(receipt["outputs"]) <= store.OUTPUT_PAGE_ROWS
                rows.extend(receipt["outputs"])
                if receipt["outputs_complete"]:
                    break
                frame = {**frame, "outputs_cursor": receipt["outputs_cursor"]}
            assert len(rows) == 70 and all(row["text"].startswith("Allowed") for row in rows)
            assert len({row["output_id"] for row in rows}) == 70
    finally:
        finish.set()




async def test_durable_output_and_same_id_recovery(launch_turns, surface_runtime):
    """SURFACE-PULL-003: committed output survives reconnect and exact input retry."""
    from core.message_mirror import persist_agent_message_async
    runtime = surface_runtime
    bearer, _ = await _register(runtime)
    engine = get_cached_sqlite_engine()
    published, finish = asyncio.Event(), asyncio.Event()
    async def run(_sid, context, text, **_):
        _bind_test_native_start(engine, context)
        await persist_agent_message_async(context, "result", "Hello 🎧. Ready.",
                                          metadata={"turn_id": context.platform_specific["turn_token"]}, final_reply=True)
        published.set()
        await finish.wait()
        runtime.controller.session_turns._terminalize_durable_turn(
            context.platform_specific["turn_token"], "completed", settled_by="terminal_result", evidence_kind="test_terminal")
    launch_turns(runtime, run)
    frame = {"type": "input.text", "request_id": "r1", "text": "Final transcript"}
    try:
        async with _socket(runtime, bearer) as socket:
            await _open(socket)
            await _send(socket, frame)
            accepted = await _recv(socket)
            await asyncio.wait_for(published.wait(), 4)
            await _send(socket, {"type": "request.status", "request_id": "r1"})
            live = await _recv(socket)
            assert not live["completed"] and live["outputs_complete"]
            assert [s["text"] for s in live["outputs"][0]["sentences"]] == ["Hello 🎧.", "Ready."]
            finish.set()
            terminal = await _poll(socket, "r1", terminal=True)
        async with _socket(runtime, bearer) as socket:
            await _open(socket)
            await _send(socket, {"type": "request.status", "request_id": "r1"})
            recovered = await _recv(socket)
            assert recovered["completed"] and recovered["outputs"] == terminal["outputs"]
            await _send(socket, frame)
            duplicate = await _recv(socket)
            assert duplicate["type"] == "input.accepted" and duplicate["duplicate"]
            assert duplicate["delivery_id"] == accepted["delivery_id"]
            assert duplicate["outputs"] == recovered["outputs"]
    finally:
        finish.set()


async def test_socket_terminal_projection_failure(surface_runtime, monkeypatch):
    from storage import surface_text as store
    monkeypatch.setattr(store, "lifecycle", lambda *_: state(completed=True))
    def fail(*_):
        raise wire.SurfaceError("request_unavailable", 503)
    monkeypatch.setattr(store, "output_page", fail)
    bearer, _ = await _register(surface_runtime)
    async with _socket(surface_runtime, bearer) as socket:
        await _open(socket)
        await _send(socket, {"type": "request.status", "request_id": "r1"})
        result = await _recv(socket)
        assert result["completed"] and not result["outputs_complete"] and result["outputs_error"] == "request_unavailable"


async def test_socket_retryable_status_errors(surface_runtime, monkeypatch):
    from storage import surface_text as store
    attempts = []
    def lifecycle(_link, rid):
        attempts.append(rid)
        if len(attempts) in (1, 2, 4):
            raise wire.SurfaceError("surface_registry_unavailable", 503)
        return state(completed=len(attempts) >= 5)
    monkeypatch.setattr(store, "lifecycle", lifecycle)
    monkeypatch.setattr(store, "output_page", lambda *_: {"outputs": [], "outputs_complete": True, "after": 0, "lifecycle": state(completed=len(attempts) >= 5)})
    bearer, _ = await _register(surface_runtime)
    async with _socket(surface_runtime, bearer) as socket:
        await _open(socket)
        for attempt in range(1, 6):
            await _send(socket, {"type": "request.status", "request_id": "r1"})
            result = await _recv(socket)
            assert result["request_id"] == "r1"
            if attempt in (1, 2, 4):
                assert result == {"type": "request.error", "request_id": "r1", "code": "surface_registry_unavailable", "retryable": True}
            else:
                assert result["type"] == "request.status" and result["completed"] is (attempt == 5)
    assert attempts == ["r1"] * 5
    assert [wire.request_retry_delay(i) for i in range(8)] == [.25, .5, 1, 2, 4, 5, 5, 5]


# Reuse the established foreground publisher and durable attribution scenarios.
from dataclasses import replace
from core.services.agent_steering import SteerOutcome, result as steer_result
from storage import message_deliveries as deliveries

def _snapshot(link, rid):
    from storage import surface_text
    status = surface_text.lifecycle(link, rid)
    return {**status, **surface_text.output_page(link, rid, status.get("turn_id"))}

async def _reply(context, text):
    from core.message_mirror import persist_agent_message_async
    return await persist_agent_message_async(context, "result", text,
        metadata={"turn_id": context.platform_specific["turn_token"]}, final_reply=True)

def test_text_validation_and_scalar_spans():
    from core.handlers.surface_text import transcript, sentences, spoken_text
    assert transcript({"type": "input.text", "request_id": "r1", "text": " Hi! "}) == ("r1", "Hi!")
    for patch in ({"text": ""}, {"text": "x" * 2001}, {"text": "\ud800"}, {"metadata": {}},
                  {"session_id": "ses_main"}, {"target": {}}, {"request_id": ""}, {"text": "\0"}):
        with pytest.raises(wire.SurfaceError):
            transcript({"type": "input.text", "request_id": "r1", "text": "Hi!", **patch})
    text = "Hi 🎧! Rain。 Final tail"
    parts = list(sentences(text))
    assert [part[2] for part in parts] == ["Hi 🎧!", "Rain。", "Final tail"]
    assert all(text[start:end] == part for start, end, part in parts)
    assert parts[0][:2] == (0, 5)
    assert spoken_text("Hello **world**. `secret()`\n\n```py\nhidden()\n```\n\nDone.", "Partner") == "Hello world. Done."
    assert spoken_text("topologically topographical sesquicentennial", "Partner") == "topologically topographical sesquicentennial"
    assert spoken_text("@<bot:main> and @<bot:crypto> #<ses1234567890> @<agent:codex>.", "Partner") == "Partner and ."
    assert spoken_text(
        "Wrote to @<mail:pm@example> and @<mail:ops@sample>.",
        "Partner",
        mail_names={"pm@example": "Sam", "ops@sample": None},
    ) == "Wrote to Sam and ops."
    assert spoken_text("Ping @<mail:ops@sample> and @<mail:bad>.", "Partner") == "Ping ops and ."

async def _foreground(engine, runtime, context, text, *, answer=None):
    """Invoke the real foreground CLI control handler, including its live-call fence."""
    from core.agent_core.messages import ToolCallBlock
    from core.agent_core.tools.base import CallInstance, ToolResult
    from core.control_requests import new_request
    from core.handlers.cli_requests import handle_control_request
    from core.speech_route import ENV
    from storage.agent_transcript import SQLiteTranscriptStore
    from tests.agent_core.fakes import assistant
    from tests.test_partner_speech import _running
    from tests.test_speech_route import _tool
    from uuid import uuid4

    tid = context.platform_specific["turn_token"]
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE session_turns SET terminal_evidence_json=json_set(terminal_evidence_json,'$.speaks_by_send',json('true')) WHERE id=?", (tid,))
    block = ToolCallBlock(uuid4().hex, "bash", {"command": "vibe send main"})
    entry = await SQLiteTranscriptStore(engine).append_response(
        "ses_main", assistant("", calls=(block,)), final=False, turn_id=tid,
    )
    call = CallInstance("ses_main", entry.row_id, entry.context_seq, block.id)

    async def execute(_, ctx):
        request = replace(new_request("message.send", {
            "message": text, "address": "main" + (f"/{answer}" if answer else ""),
            "queue": False, "no_reply": False, "speech_call": ctx.env[ENV], "operation_key": uuid4().hex,
        }), caller_env={"AVIBE_SESSION_ID": "ses_main"})
        result = await handle_control_request(runtime.controller, request.to_payload())
        assert result["payload"]["ok"], result
        assert (await handle_control_request(runtime.controller, request.to_payload())) == result
        return ToolResult(())

    with _running(tid, call):
        await _tool(tid, call, execute)

@pytest.mark.parametrize("source", ["same", "surface", "web", "im", "automation"])
async def test_current_turn_steer_has_one_private_stream(launch_turns, surface_runtime, source):
    """SURFACE-TEXT-003: accepted steers preserve Turn identity and truthful ownership."""
    from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
    from storage import room_numbers
    from storage.device_surface_registry import authenticate

    runtime = surface_runtime
    bearer, _ = await _register(runtime)
    other, _ = await _register(runtime)
    engine = get_cached_sqlite_engine()
    from storage import surface_text
    contexts = []
    began, finish = asyncio.Event(), asyncio.Event()

    async def run(_sid, context, text, **_kwargs):
        _bind_test_native_start(engine, context)
        contexts.append(context)
        began.set()
        await finish.wait()

    manager = runtime.controller.session_turns
    launch_turns(runtime, run)
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    try:
        async with _socket(runtime, bearer) as socket:
            await _open(socket)
            await _send(socket, {"type": "input.text", "request_id": "first", "text": "First question."})
            assert (await _recv(socket))["type"] == "input.accepted"
            await asyncio.wait_for(began.wait(), 5)
            tid = (await _poll(socket, "first"))["turn_id"]
            await _reply(contexts[0], "Before steer.")
            assert (await _poll(socket, "first"))["outputs"]
            if source in ("same", "surface"):
                selected = bearer if source == "same" else other
                state, created = surface_text.reserve(authenticate(selected), "second", "Second question.")
                assert created
                did = state["delivery_id"]
            else:
                provenance = "web_composer" if source == "web" else "im" if source == "im" else "harness"
                with engine.begin() as conn:
                    did = deliveries.new_delivery_id()
                    admit_input(conn, InputEnvelope(
                        session_id="ses_main", scope_id=None, sender=InputSender("user" if source != "automation" else "harness"),
                        kind="user", provenance=InputProvenance(source=provenance),
                        dispatch_text="Second question.", text="Second question.", to_bot=True,
                    ), delivery_id=did)
            response = await runtime.owner.post("/internal/dispatch_async", json={"session_id": "ses_main", "user_message_id": did})
            assert response.status_code == 202, response.text
            with engine.connect() as conn:
                row = deliveries.get_delivery(conn, did)
                assert row["state"] == "accepted" and row["turn_id"] == tid, row
                parent = room_numbers.number_for(conn, "ses_main", row["message_id"])
            assert len(contexts) == 1 and manager._steer.await_count == 1
            await _reply(contexts[0], "After steer.")
            view = _snapshot(authenticate(bearer), "first")
            visible = [item["text"] for item in view["outputs"]]
            if source == "same":
                assert visible == ["Before steer.", "After steer."]
                second = _snapshot(authenticate(bearer), "second")
                assert second["stream_request_id"] == "first"
            else:
                assert visible == []
                with engine.connect() as conn:
                    initial = deliveries.get_delivery(conn, view["delivery_id"])
                    own = room_numbers.number_for(conn, "ses_main", initial["message_id"])
                await _foreground(engine, runtime, contexts[0], "Addressed to the first caller.", answer=own)
                assert [item["text"] for item in _snapshot(authenticate(bearer), "first")["outputs"]] == [
                    "Addressed to the first caller.",
                ]
                if source == "surface":
                    await _foreground(engine, runtime, contexts[0], "Only the second caller.", answer=parent)
                    foreign = _snapshot(authenticate(other), "second")
                    assert [item["text"] for item in foreign["outputs"]] == ["Only the second caller."]
    finally:
        finish.set()

async def test_invalid_input_and_failed_storage_never_claim_success(surface_runtime, monkeypatch):
    """SURFACE-TEXT-004: malformed or failed admission cannot leave a phantom claim."""
    from sqlalchemy.exc import OperationalError

    from storage import surface_text
    runtime = surface_runtime
    bearer, _ = await _register(runtime)
    async with _socket(runtime, bearer) as socket:
        await _open(socket)
        for patch, code in (({"text": ""}, "invalid_text"), ({"text": "a" * 2001}, "invalid_text"),
                            ({"session_id": "ses_main"}, "invalid_payload"), ({"metadata": {}}, "invalid_payload"),
                            ({"request_id": ""}, "invalid_request_id")):
            await _send(socket, {"type": "input.text", "request_id": "bad", "text": "Hello", **patch})
            answer = await _recv(socket)
            assert answer["type"] == "request.error" and answer["code"] == code

        def fail(*args, **kwargs):
            raise OperationalError("private query", {}, Exception("private detail"))

        with monkeypatch.context() as patch:
            patch.setattr(surface_text, "admit_input", fail)
            await _send(socket, {"type": "input.text", "request_id": "write-failed", "text": "Hello"})
            assert await _recv(socket) == {"type": "request.error", "code": "surface_registry_unavailable",
                                          "request_id": "write-failed", "retryable": True}
        await _send(socket, {"type": "request.status", "request_id": "write-failed"})
        assert (await _recv(socket))["code"] == "request_not_found"
    with get_cached_sqlite_engine().connect() as conn:
        assert not conn.execute(select(device_surface_requests)).first()
    runtime.controller.message_handler.handle_user_message.assert_not_awaited()
    from storage.device_surface_registry import authenticate

    state, _ = surface_text.reserve(authenticate(bearer), "unconfirmed", "Unconfirmed native start")
    with get_cached_sqlite_engine().begin() as conn:
        row = deliveries.get_delivery(conn, state["delivery_id"])
        deliveries.cas_delivery(conn, row["id"], expected_version=row["version"], expected_states=("reserved",),
                                values={"state": "retired"},
                                history_event={"kind": "start", "outcome": deliveries.START_UNCONFIRMED})
        row = deliveries.get_delivery(conn, row["id"])
        deliveries.cas_delivery(conn, row["id"], expected_version=row["version"], expected_states=("retired",),
                                values={}, history_event={"kind": "unconfirmed_dismissed"})
    async with _socket(runtime, bearer) as socket:
        await _open(socket)
        await _send(socket, {"type": "request.status", "request_id": "unconfirmed"})
        status = await _recv(socket)
        assert status["state"] == "retired" and status["reason"] == "dispatch_unconfirmed"
        assert status["completed"] and status["outputs_complete"]
        await _send(socket, {"type": "heartbeat"})
        assert await _recv(socket) == {"type": "heartbeat"}
    with get_cached_sqlite_engine().begin() as conn:
        row = deliveries.get_delivery(conn, state["delivery_id"])
        deliveries.cas_delivery(conn, row["id"], expected_version=row["version"], expected_states=("retired",),
                                values={}, history_event={"kind": "retire", "reason": "session_archived"})
    assert surface_text.lifecycle(authenticate(bearer), "unconfirmed")["reason"] == "not_delivered"

async def test_socket_multiple_steers_share_durable_stream(launch_turns, surface_runtime):
    """SURFACE-PULL-002: multiple inputs share one Turn and remain independently readable."""
    runtime = surface_runtime
    bearer, _ = await _register(runtime)
    engine = get_cached_sqlite_engine()
    contexts = []
    published, release = asyncio.Event(), asyncio.Event()
    manager = runtime.controller.session_turns
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    async def run(_sid, context, text, **_):
        _bind_test_native_start(engine, context)
        contexts.append(context)
        await _foreground(engine, runtime, context, "First sentence.")
        published.set()
        await release.wait()
        manager._terminalize_durable_turn(context.platform_specific["turn_token"], "completed",
                                         settled_by="terminal_result", evidence_kind="test_terminal")
    launch_turns(runtime, run)
    try:
        async with _socket(runtime, bearer) as socket:
            await _open(socket)
            for rid, text in (("first", "First transcript"), ("second", "Second transcript"), ("third", "Third transcript")):
                await _send(socket, {"type": "input.text", "request_id": rid, "text": text})
                assert (await _recv(socket))["type"] == "input.accepted"
                if rid == "first":
                    await asyncio.wait_for(published.wait(), 5)
            async with asyncio.timeout(5):
                while manager._steer.await_count < 2:
                    await asyncio.sleep(.01)
            assert len(contexts) == 1
            await _foreground(engine, runtime, contexts[0], "Later sentence.")
            release.set()
            receipts = [await _poll(socket, rid, terminal=True) for rid in ("first", "second", "third")]
            assert all(r["completed"] and r["outputs_complete"] for r in receipts)
            assert len({r["turn_id"] for r in receipts}) == 1
            assert all(r["stream_request_id"] == "first" for r in receipts)
            assert [r["text"] for r in receipts[0]["outputs"]] == ["First sentence.", "Later sentence."]
    finally:
        release.set()


async def test_active_status_is_read_only_and_indexed(launch_turns, surface_runtime, monkeypatch):
    """SURFACE-PULL-006: an accepted Turn is readable under a held writer; SQL is bounded by Turn."""
    from sqlalchemy import event
    from storage import surface_text as store, device_surface_registry as registry
    from storage.models import MESSAGE_TURN_ID_SQL
    runtime = surface_runtime
    bearer, _ = await _register(runtime)
    engine = get_cached_sqlite_engine()
    finish = asyncio.Event()
    async def run(_sid, context, text, **_):
        _bind_test_native_start(engine, context)
        await finish.wait()
    launch_turns(runtime, run)
    async with _socket(runtime, bearer) as socket:
        await _open(socket)
        await _send(socket, {"type": "input.text", "request_id": "active", "text": "Hello"})
        await _recv(socket)
        active = await _poll(socket, "active")
        link = registry.authenticate(bearer)
        def forbidden(*_):
            raise AssertionError("status must never take the writer")
        monkeypatch.setattr(registry, "request_transaction", forbidden)
        reads, queries = get_cached_sqlite_engine(read_only=True), []
        def capture(_conn, _cursor, statement, parameters, _context, _many):
            if MESSAGE_TURN_ID_SQL in statement and "FROM messages" in statement:
                queries.append((statement, parameters))
        event.listen(reads, "before_cursor_execute", capture)
        try:
            with engine.connect() as writer:
                writer.exec_driver_sql("BEGIN IMMEDIATE")
                page = await asyncio.wait_for(asyncio.to_thread(_snapshot, link, "active"), 1)
                assert page["turn_id"] == active["turn_id"]
                writer.rollback()
        finally:
            event.remove(reads, "before_cursor_execute", capture)
            finish.set()
        assert queries
        with reads.connect() as conn:
            statement, parameters = queries[0]
            plan = str(conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all())
            assert "SEARCH messages" in plan and "SCAN messages" not in plan and "USE TEMP B-TREE" not in plan
        assert store.lifecycle(link, "active")["turn_id"] == active["turn_id"]


async def test_carried_steer_keeps_request_open_until_successor_turn(launch_turns, surface_runtime):
    """SURFACE-TEXT-010: the existing carry owner moves an unread steer, without a false terminal event."""
    from storage.models import session_turns
    from storage.device_surface_registry import authenticate
    from tests.test_stop_keeps_unread import _STOP_ASKED
    from storage import room_numbers

    runtime = surface_runtime
    bearer, _ = await _register(runtime)
    engine = get_cached_sqlite_engine()
    manager = runtime.controller.session_turns
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    began, finish = asyncio.Event(), asyncio.Event()
    running = []

    async def run(_sid, context, text, **_kwargs):
        running.append(asyncio.current_task())
        _bind_test_native_start(engine, context)
        began.set()
        await finish.wait()

    launch_turns(runtime, run)
    try:
        async with _socket(runtime, bearer) as socket:
            await _open(socket)
            await _send(socket, {"type": "input.text", "request_id": "first", "text": "First"})
            await _recv(socket)
            await asyncio.wait_for(began.wait(), 5)
            tid = (await _poll(socket, "first"))["turn_id"]
            with engine.begin() as conn:
                conn.execute(session_turns.update().where(session_turns.c.id == tid).values(backend="vibey"))
            await _send(socket, {"type": "input.text", "request_id": "unread", "text": "Not read yet"})
            accepted = await _recv(socket)
            await _poll(socket, "unread")
            with engine.begin() as conn:
                unread = deliveries.get_delivery(conn, accepted["delivery_id"])
                number = room_numbers.number_for(conn, "ses_main", unread["message_id"])
                conn.execute(session_turns.update().where(session_turns.c.id == tid).values(_STOP_ASKED))
                deliveries.terminalize_turn(conn, tid, outcome="canceled", settled_by="stopped",
                                           evidence_kind="terminal_result", evidence={})
            state = _snapshot(authenticate(bearer), "unread")
            assert state["carried"] and not state["completed"] and "turn_id" not in state
            assert state["delivery_id"] == accepted["delivery_id"] + "~carry"
            assert (await _poll(socket, "first", terminal=True))["completed"]
            async def answer(_sid, context, text, **_kwargs):
                _bind_test_native_start(engine, context)
                await _foreground(engine, runtime, context, "Answer after carry.", answer=number)
                manager._terminalize_durable_turn(context.platform_specific["turn_token"], "completed",
                                                 settled_by="terminal_result", evidence_kind="test_terminal")

            launch_turns(runtime, answer)
            finish.set()
            await asyncio.wait_for(asyncio.shield(running[0]), 5)
            await manager.drain_delivery_queue("ses_main")
            receipt = await _poll(socket, "unread", terminal=True)
            assert receipt["turn_id"] != tid
            assert [row["text"] for row in receipt["outputs"]] == ["Answer after carry."]
    finally:
        finish.set()

async def test_distinct_surfaces_materialize_distinct_answer_numbers(surface_runtime):
    """SURFACE-TEXT-011: two queued Surfaces cannot collapse into one numbered input."""
    from core.session_turns import _collect_delivery_segment
    from storage.device_surface_registry import authenticate
    from storage import room_numbers

    from storage import surface_text
    first, _ = await _register(surface_runtime)
    second, _ = await _register(surface_runtime)
    ids = [surface_text.reserve(authenticate(bearer), "queued", text)[0]["delivery_id"]
           for bearer, text in ((first, "First caller"), (second, "Second caller"))]
    numbers = []
    with get_cached_sqlite_engine().begin() as conn:
        waiting = [deliveries.get_delivery(conn, did) for did in ids]
        payloads = [deliveries.delivery_payload(row) for row in waiting]
        assert len(_collect_delivery_segment(payloads)) == 1
        for row in waiting:
            tid = deliveries.new_turn_id()
            deliveries.claim_start_batch(conn, turn_id=tid, session_id="ses_main", backend="codex",
                                         deliveries=[row], dispatch_text=row["dispatch_text"])
            turn = deliveries.get_turn(conn, tid)
            deliveries.bind_native_start(conn, tid, expected_version=turn["version"],
                                         runtime_key=tid, runtime_turn_id=tid, native_turn_id=tid)
            deliveries.materialize_start_acceptance(conn, turn_id=tid, evidence={})
            saved = deliveries.get_delivery(conn, row["id"])
            numbers.append(room_numbers.number_for(conn, "ses_main", saved["message_id"]))
            deliveries.terminalize_turn(conn, tid, outcome="completed", settled_by="terminal_result",
                                       evidence_kind="terminal_result")
        assert all(numbers) and numbers[0] != numbers[1]


async def test_projection_exception_preserves_lifecycle(monkeypatch):
    """A projection library failure cannot replace the durable terminal result."""
    from core.handlers import surface_text as handler_module
    from storage import surface_text as store
    handler = conversation(monkeypatch, terminal=True)
    monkeypatch.setattr(store, "output_page", lambda *_: {
        "outputs": [{"output_id": "m1", "request_id": "r1", "text": "Hello"}],
        "outputs_complete": True, "after": 1, "lifecycle": state(completed=True),
    })
    def broken(*_):
        raise ValueError("private projection detail")
    monkeypatch.setattr(handler_module, "spoken_text", broken)
    receipt = await handler.frame({"type": "request.status", "request_id": "r1"})
    assert receipt["completed"] and receipt["delivery_id"] == "d1"
    assert receipt["outputs_error"] == "request_unavailable" and not receipt["outputs_complete"]




@pytest.mark.parametrize("kind", [["input.text"], {"type": "input.text"}])
async def test_malformed_type_keeps_valid_id_correlated(surface_runtime, kind):
    """An unhashable type is a permanent request error, not a socket crash."""
    bearer, _ = await _register(surface_runtime)
    async with _socket(surface_runtime, bearer) as socket:
        await _open(socket)
        await _send(socket, {"type": kind, "request_id": "valid-id"})
        assert await _recv(socket) == {"type": "request.error", "request_id": "valid-id",
                                       "code": "invalid_frame", "retryable": False}
        await _send(socket, {"type": "heartbeat"})
        assert await _recv(socket) == {"type": "heartbeat"}


async def test_socket_unicode_steer_preserves_active_request(launch_turns, surface_runtime):
    """An in-budget Unicode steer reaches durable admission without replacing active work."""
    runtime = surface_runtime
    bearer, _ = await _register(runtime)
    engine = get_cached_sqlite_engine()
    began, finish = asyncio.Event(), asyncio.Event()
    manager = runtime.controller.session_turns
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    async def run(_sid, context, text, **_):
        _bind_test_native_start(engine, context)
        began.set()
        await finish.wait()
        manager._terminalize_durable_turn(context.platform_specific["turn_token"], "completed",
                                         settled_by="terminal_result", evidence_kind="test_terminal")
    launch_turns(runtime, run)
    try:
        async with _socket(runtime, bearer) as socket:
            await _open(socket)
            await _send(socket, {"type": "input.text", "request_id": "first", "text": "Keep working"})
            assert (await _recv(socket))["type"] == "input.accepted"
            await asyncio.wait_for(began.wait(), 5)
            await socket.send(json.dumps({"type": "input.text", "request_id": "unicode", "text": "你" * 700}, ensure_ascii=False))
            assert (await _recv(socket))["type"] == "input.accepted"
            async with asyncio.timeout(5):
                # The row is written once the steer has been accepted, a moment after it was sent.
                while True:
                    with engine.connect() as conn:
                        if conn.scalar(select(messages.c.id).where(messages.c.content_text == "你" * 700)):
                            break
                    await asyncio.sleep(.01)
            manager._steer.assert_awaited_once()
            finish.set()
            receipts = [await _poll(socket, rid, terminal=True) for rid in ("first", "unicode")]
            assert all(receipt["completed"] for receipt in receipts)
    finally:
        finish.set()
