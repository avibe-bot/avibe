from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.agent_output import DeliveryReceipt
from core.handlers.session_handler import ClaudeInputNotSentError
from core.message_dispatcher import ConsolidatedMessageDispatcher
from core.native_dispatch_phase import (
    DISPATCH_PHASE_PREWRITE,
    backend_dispatch_attempted,
    prewrite_failure_evidence,
    set_dispatch_phase,
)
from modules.claude_sdk_compat import TextBlock, ToolResultBlock, ToolUseBlock, UserMessage
from modules.agents.base import AgentRequest
from modules.agents.claude_agent import ClaudeAgent
from modules.im import MessageContext

from tests.test_claude_agent_initiated_turn import _ActivityDeliveryClient, _build_agent, _dispatcher_owned_emit, _install_activity_dispatcher


class TaskStartedMessage:
    subtype = "task_started"

    def __init__(self, task_id: str, *, tool_use_id: str | None = None):
        self.task_id = task_id
        self.description = f"Run {task_id}"
        self.task_type = "local_agent"
        self.tool_use_id = tool_use_id
        self.data = {}


class TaskNotificationMessage:
    subtype = "task_notification"

    def __init__(self, task_id: str, summary: str):
        self.task_id = task_id
        self.status = "completed"
        self.summary = summary
        self.output_file = f"/tmp/{task_id}.output"
        self.data = {}


_MISSING = object()


class ResultMessage:
    subtype = "success"
    duration_ms = 1
    session_id = "claude-native-session"

    def __init__(self, text: str, *, origin=_MISSING):
        self.result = text
        if origin is not _MISSING:
            self.origin = origin


class AssistantMessage:
    error = ""
    usage = None

    def __init__(self, *content):
        self.content = list(content)


def _block(block_type, **values):
    block = object.__new__(block_type)
    for name, value in values.items():
        setattr(block, name, value)
    return block


def _failure_assistant(text: str = "transport failed"):
    message = AssistantMessage(_block(TextBlock, text=text))
    message.is_error = True
    message.error = text
    return message


def _context(composite_key: str, *, turn_token: str = "human-turn"):
    return SimpleNamespace(
        user_id="U1",
        channel_id="C1",
        platform="avibe",
        platform_specific={
            "agent_runtime_turn_key": composite_key,
            "agent_runtime_turn_token": "runtime-token",
            "turn_token": turn_token,
            "agent_session_id": "sess-provenance",
        },
    )


def _pending_request(composite_key: str):
    payload = dict(_context(composite_key).platform_specific)
    return SimpleNamespace(
        context=SimpleNamespace(platform_specific=payload),
        output=None,
        output_activities=[],
    )


def _client(messages):
    class _Client:
        def receive_messages(self):
            async def _iterate():
                for message in messages:
                    yield message

            return _iterate()

    return _Client()


def _failing_client(messages, error):
    class _Client:
        def receive_messages(self):
            async def _iterate():
                for message in messages:
                    yield message
                raise error

            return _iterate()

    return _Client()


class _ToolcallFormatter:
    @staticmethod
    def format_assistant_message(parts):
        return "\n".join(parts)

    @staticmethod
    def format_toolcall(name, input_data, **_kwargs):
        return f"{name}({input_data['command']})"

    @staticmethod
    def format_toolcall_label(name, input_data, **_kwargs):
        return f"{name}: {input_data['command']}"


def _bash(tool_id: str, command: str):
    return _block(ToolUseBlock, id=tool_id, name="Bash", input={"command": command})


def _agent(tool_id: str, command: str):
    """An ``Agent`` call without ``run_in_background``: background by default."""

    return _block(ToolUseBlock, id=tool_id, name="Agent", input={"command": command})


def _visible_emits(agent):
    return [
        (call.args[1], call.args[2])
        for call in agent.controller.emit_agent_message.await_args_list
        if len(call.args) > 2 and call.args[1] in {"assistant", "toolcall", "output", "result"}
    ]


def _start_competing_activity(service, key: str) -> None:
    """Start output that no pending human Turn owns, so its phase is contested."""

    service.activities.start(
        backend="claude",
        runtime_key=key,
        session_id="sess-competing",
        activity_id="background-task",
        kind="local_agent",
        turn_id="background-turn",
    )


def _task_pair(task_id: str):
    return [
        TaskStartedMessage(task_id),
        TaskNotificationMessage(task_id, f"{task_id} finished"),
    ]


class ClaudeResultProvenanceTests(unittest.IsolatedAsyncioTestCase):
    async def _receive(self, messages, *, key="session-provenance:/tmp/work"):
        agent, service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))
        await agent._receive_messages(
            _client(messages),
            "sess-provenance",
            "/tmp/work",
            context,
            composite_key=key,
        )
        return agent, service, request

    async def test_notification_before_human_result_does_not_claim_human_turn(self):
        messages = [
            *_task_pair("task-before-human"),
            ResultMessage("human reply", origin={"kind": "human"}),
            ResultMessage("background reply", origin={"kind": "task-notification"}),
        ]

        agent, _service, request = await self._receive(messages)

        self.assertEqual(agent.emit_result_message.await_count, 2)
        human_call, activity_call = agent.emit_result_message.await_args_list
        self.assertIs(human_call.kwargs["request"], request)
        self.assertTrue(activity_call.kwargs["output"].detached)
        self.assertEqual(
            activity_call.kwargs["output"].activity_ids,
            ("task-before-human",),
        )
        self.assertFalse(agent._has_pending_requests("session-provenance:/tmp/work"))

    async def test_a_look_that_its_own_turn_started_is_followed_back_to_who_asked(self):
        """"Tell me when it is green": it looks in the background, looks again from its own Turn, and then only writes."""
        key = "session:/tmp/work"
        agent, service = _build_agent()
        del agent._adopt_pending_turn_token  # The real one: which Turn runs is what this is about.
        agent._get_formatter = lambda _context: _ToolcallFormatter()
        _install_activity_dispatcher(agent, _ActivityDeliveryClient())
        context = MessageContext("U", "C", "discord", "T", "1", {
            "agent_session_id": "session", "turn_token": "turn-his", "agent_runtime_turn_key": key, "speaks_by_send": True,
            "agent_session_target": {"id": "session", "agent_backend": "claude"}})
        own, ends = [], []

        def register(started):
            own.append(f"turn-own-{len(own) + 1}")
            started.platform_specific["turn_token"] = own[-1]
            return True

        agent.controller.session_turns.register_agent_initiated_turn = register
        agent.controller.session_turns.on_terminal_result = Mock()
        retire = agent._retire_synthetic_pending_owner

        async def ended(*args, last_words=None, **kwargs):
            ends.append(last_words)
            return await retire(*args, last_words=last_words, **kwargs)

        agent._retire_synthetic_pending_owner = ended

        async def frames():
            agent._pending_requests.setdefault(key, []).append(AgentRequest(context, "ask", "ask", "/tmp/work", "session", key, "discord::C"))
            for frame in (
                AssistantMessage(_agent("tool-1", "look")), TaskStartedMessage("look-1", tool_use_id="tool-1"),
                ResultMessage("I look.", origin={"kind": "human"}),
                TaskNotificationMessage("look-1", "done"),
                AssistantMessage(_agent("tool-2", "look again")), TaskStartedMessage("look-2", tool_use_id="tool-2"),
                ResultMessage("Not yet.", origin={"kind": "task-notification"}),
                TaskNotificationMessage("look-2", "done"),
                ResultMessage("All green.", origin={"kind": "task-notification"}),
            ):
                yield frame

        with (patch("core.message_dispatcher.persist_agent_message", return_value=None), patch("core.message_dispatcher.persist_silent_terminal"),
              patch("core.message_dispatcher.agent_message_exists", return_value=False),
              patch.object(ConsolidatedMessageDispatcher, "_who_waits_for_the_end", return_value=(False, False))):
            await agent._receive_messages(SimpleNamespace(receive_messages=frames), "session", "/tmp/work", context)
        self.assertEqual([end.get("origin_turn") for end in ends if end], ["turn-his", "turn-own-1"])

    async def test_task_result_before_human_result_is_detached_then_human_settles(self):
        messages = [
            *_task_pair("task-before-human"),
            ResultMessage("background reply", origin={"kind": "task-notification"}),
            ResultMessage("human reply", origin={"kind": "human"}),
        ]

        agent, _service, request = await self._receive(messages)

        self.assertEqual(agent.emit_result_message.await_count, 2)
        activity_call, human_call = agent.emit_result_message.await_args_list
        self.assertTrue(activity_call.kwargs["output"].detached)
        self.assertIs(human_call.kwargs["request"], request)
        self.assertFalse(agent._has_pending_requests("session-provenance:/tmp/work"))

    async def test_human_result_preserves_detached_activity_until_followup_result(self):
        key = "session-human-before-detached:/tmp/work"
        agent, service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        service.activities.start(
            backend="claude",
            runtime_key=key,
            session_id="sess-human-before-detached",
            activity_id="task-detached-first",
            kind="local_agent",
            turn_id="background-turn",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=key,
            activity_id="task-detached-first",
            status="completed",
            metadata={"summary": "background finished"},
            expects_output=True,
        )
        detached = service.activities.claim_completed_output("claude", key)
        self.assertIsNotNone(detached)
        agent._retain_activity_output_record(key, [detached])
        agent.emit_result_message = _dispatcher_owned_emit(service)

        await agent._receive_messages(
            _client(
                [
                    ResultMessage("human reply", origin={"kind": "human"}),
                    ResultMessage(
                        "background reply",
                        origin={"kind": "task-notification"},
                    ),
                ]
            ),
            "sess-human-before-detached",
            "/tmp/work",
            context,
            composite_key=key,
        )

        self.assertEqual(agent.emit_result_message.await_count, 2)
        human_call, activity_call = agent.emit_result_message.await_args_list
        self.assertIs(human_call.kwargs["request"], request)
        self.assertNotIn("output", human_call.kwargs)
        self.assertIsNone(activity_call.kwargs.get("request"))
        self.assertTrue(activity_call.kwargs["output"].detached)
        self.assertEqual(
            activity_call.kwargs["output"].activity_ids,
            ("task-detached-first",),
        )
        self.assertFalse(agent._has_pending_requests(key))
        self.assertFalse(service.activities.has_completed_output("claude", key))

    async def test_buffered_assistant_frames_replay_after_human_result_classification(self):
        key = "session-buffered-provenance:/tmp/work"
        agent, service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))

        class _Formatter:
            @staticmethod
            def format_assistant_message(parts):
                return "\n".join(parts)

            @staticmethod
            def format_toolcall(name, input_data, **_kwargs):
                return f"{name}({input_data['command']})"

            @staticmethod
            def format_toolcall_label(name, input_data, **_kwargs):
                return f"{name}: {input_data['command']}"

        agent._get_formatter = lambda _context: _Formatter()
        messages = [
            TaskStartedMessage("task-buffer"),
            AssistantMessage(
                _block(TextBlock, text="progress from the foreground phase"),
            ),
            AssistantMessage(
                _block(
                    ToolUseBlock,
                    id="tool-buffer",
                    name="Bash",
                    input={"command": "pwd"},
                ),
                _block(TextBlock, text="final foreground phase"),
            ),
            ResultMessage("human reply", origin={"kind": "human"}),
        ]

        await agent._receive_messages(
            _client(messages),
            "sess-buffered-provenance",
            "/tmp/work",
            context,
            composite_key=key,
        )

        assistant_calls = [
            call
            for call in agent.controller.emit_agent_message.await_args_list
            if len(call.args) > 1 and call.args[1] in {"assistant", "toolcall"}
        ]
        self.assertEqual(
            [(call.args[1], call.args[2]) for call in assistant_calls],
            [
                ("assistant", "progress from the foreground phase"),
                ("toolcall", "Bash(pwd)"),
            ],
        )
        self.assertEqual(agent.emit_result_message.await_count, 1)
        self.assertIs(agent.emit_result_message.await_args.kwargs["request"], request)
        self.assertFalse(service.activities.has_completed_output("claude", key))

    async def test_replayed_human_input_proves_turn_owner_before_result(self):
        # A task an earlier Turn started (a dev server) keeps running, so it
        # competes with every later human Turn. Claude runs one turn at a time
        # and replays the input that starts a human turn before any Assistant
        # frame of it; only that first frame proves who the turn answers.
        human = {"kind": "human"}
        notification = {"kind": "task-notification"}
        progress = [("assistant", "progress"), ("toolcall", "Bash(pwd)")]
        cases = [
            (
                "human replay starts the turn",
                [UserMessage(content="check the build", origin=human)],
                progress,
                False,
            ),
            (
                "lingering task finishes inside the human turn",
                [
                    UserMessage(content="check the build", origin=human),
                    TaskNotificationMessage("dev-server", "dev server exited"),
                    UserMessage(content="<task-notification>", origin=notification),
                ],
                progress,
                False,
            ),
            (
                "injected input starts the turn",
                [UserMessage(content="<task-notification>", origin=notification)],
                [],
                False,
            ),
            (
                "human input drained after Assistant output",
                [
                    AssistantMessage(_block(TextBlock, text="notification reply")),
                    UserMessage(content="check the build", origin=human),
                ],
                [],
                False,
            ),
            (
                "receiver joins a turn after it started",
                [
                    UserMessage(
                        content=[
                            _block(
                                ToolResultBlock,
                                tool_use_id="tool-earlier",
                                content="ok",
                                is_error=False,
                            )
                        ]
                    ),
                    UserMessage(content="check the build", origin=human),
                ],
                [],
                False,
            ),
            (
                "replacement receiver joins a running turn",
                [
                    TaskStartedMessage("notification-tool"),
                    UserMessage(content="check the build", origin=human),
                ],
                [],
                True,
            ),
        ]

        class _Formatter:
            @staticmethod
            def format_assistant_message(parts):
                return "\n".join(parts)

            @staticmethod
            def format_toolcall(name, input_data, **_kwargs):
                return f"{name}({input_data['command']})"

            @staticmethod
            def format_toolcall_label(name, input_data, **_kwargs):
                return f"{name}: {input_data['command']}"

        for label, turn_start, live_before_result, replaces_receiver in cases:
            with self.subTest(label):
                key = "session-proven-human-turn:/tmp/work"
                agent, service = _build_agent()
                context = _context(key)
                agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))
                agent._get_formatter = lambda _context: _Formatter()

                def visible():
                    return [
                        (call.args[1], call.args[2])
                        for call in agent.controller.emit_agent_message.await_args_list
                        if len(call.args) > 2 and call.args[1] in {"assistant", "toolcall"}
                    ]

                before_result = []

                class _Client:
                    receivers = 0

                    def receive_messages(self):
                        self.receivers += 1

                        async def failed():
                            raise RuntimeError("receiver failed")
                            yield

                        async def stream():
                            for message in turn_start:
                                yield message
                            yield AssistantMessage(_block(TextBlock, text="progress"))
                            yield AssistantMessage(
                                _block(
                                    ToolUseBlock,
                                    id="tool-pwd",
                                    name="Bash",
                                    input={"command": "pwd"},
                                ),
                                _block(TextBlock, text="final"),
                            )
                            before_result.extend(visible())
                            yield ResultMessage("final", origin=human)

                        return failed() if replaces_receiver and self.receivers == 1 else stream()

                client = _Client()


                async def receive():
                    await agent._receive_messages(
                        client,
                        "sess-proven-human-turn",
                        "/tmp/work",
                        context,
                        composite_key=key,
                    )

                if replaces_receiver:
                    # A generic receiver error keeps the client, so the receiver
                    # that the next human input starts may join a running turn.
                    agent.record_model_hub_native_failure = AsyncMock()
                    agent.controller.agent_auth_service = SimpleNamespace(
                        maybe_emit_auth_recovery_message=AsyncMock(return_value=False),
                    )
                    agent.session_handler.handle_session_error = AsyncMock(return_value=False)
                    await receive()
                request = _pending_request(key)
                agent._pending_requests[key] = [request]
                service.activities.start(
                    backend="claude",
                    runtime_key=key,
                    session_id="sess-proven-human-turn",
                    activity_id="dev-server",
                    kind="local_bash",
                    turn_id="earlier-turn",
                )
                await receive()
                for task in list(agent._activity_flush_tasks.values()):
                    task.cancel()

                self.assertEqual(before_result, live_before_result)
                # Held or live, the human Result shows each frame exactly once.
                self.assertEqual(visible()[-2:], progress)
                self.assertEqual(visible().count(progress[0]), 1)
                self.assertEqual(agent.emit_result_message.await_count, 1)
                self.assertIs(agent.emit_result_message.await_args.kwargs["request"], request)
                # The task's own output is never merged into the human reply.
                self.assertEqual(request.output_activities, [])

    async def test_buffered_foreground_tool_is_owned_before_task_started(self):
        key = "session-buffered-foreground-tool:/tmp/work"
        agent, service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))
        service.activities.start(
            backend="claude",
            runtime_key=key,
            session_id="sess-buffered-foreground-tool",
            activity_id="background-task",
            kind="local_agent",
            turn_id="background-turn",
        )

        await agent._receive_messages(
            _client(
                [
                    AssistantMessage(
                        _block(
                            ToolUseBlock,
                            id="foreground-tool",
                            name="Bash",
                            input={"command": "pwd"},
                        )
                    ),
                    TaskStartedMessage(
                        "foreground-task",
                        tool_use_id="foreground-tool",
                    ),
                    TaskNotificationMessage(
                        "foreground-task",
                        "foreground finished",
                    ),
                    ResultMessage("human reply", origin={"kind": "human"}),
                ]
            ),
            "sess-buffered-foreground-tool",
            "/tmp/work",
            context,
            composite_key=key,
        )

        self.assertFalse(service.activities.has_completed_output("claude", key))
        self.assertEqual(agent.emit_result_message.await_count, 1)
        self.assertIs(agent.emit_result_message.await_args.kwargs["request"], request)

    async def test_live_foreground_task_keeps_its_human_phase_streaming(self):
        key = "session-live-foreground-task:/tmp/work"
        agent, service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        agent._get_formatter = lambda _context: _ToolcallFormatter()
        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))
        before_result = {}

        class _Client:
            def receive_messages(self):
                async def stream():
                    yield AssistantMessage(_bash("live-tool", "sleep 60"))
                    yield TaskStartedMessage("live-task", tool_use_id="live-tool")
                    yield AssistantMessage(
                        _block(TextBlock, text="progress while the task runs"),
                        _bash("next-tool", "pwd"),
                    )
                    before_result["emitted"] = _visible_emits(agent)
                    before_result["buffered"] = list(
                        agent._buffered_assistant_messages.get(key) or ()
                    )
                    before_result["activities"] = (
                        service.activities.active_for_runtime("claude", key)
                    )
                    yield TaskNotificationMessage("live-task", "live task finished")
                    yield ResultMessage("human reply", origin={"kind": "human"})

                return stream()

        await agent._receive_messages(
            _Client(),
            "sess-live-foreground-task",
            "/tmp/work",
            context,
            composite_key=key,
        )

        # The task's parent tool was already emitted live for this human
        # phase while nothing competed, so later frames stay live too.
        self.assertEqual(
            before_result["emitted"],
            [("toolcall", "Bash(sleep 60)"), ("toolcall", "Bash(pwd)")],
        )
        self.assertEqual(before_result["buffered"], [])
        [activity] = before_result["activities"]
        self.assertEqual(activity.turn_id, "human-turn")
        self.assertTrue(activity.metadata.get("provenance_human"))
        self.assertFalse(activity.metadata.get("provenance_pending"))
        self.assertNotIn(key, agent._activity_provenance_barriers)
        self.assertEqual(agent.emit_result_message.await_count, 1)
        self.assertIs(agent.emit_result_message.await_args.kwargs["request"], request)
        self.assertFalse(agent._has_pending_requests(key))
        self.assertFalse(service.activities.has_completed_output("claude", key))

    async def test_live_task_stays_provisional_without_uncontested_foreground_proof(self):
        cases = {
            # Output not bound to this Turn appears before the task starts, so
            # ownership of later frames is contested again.
            "competing output": (_bash("live-tool", "sleep 60"), True),
            # An Agent call with no flag is a background subagent, whatever a
            # Bash call with no flag would mean.
            "default-background Agent": (_agent("live-tool", "sleep 60"), False),
        }
        for index, (label, (tool_block, compete)) in enumerate(cases.items()):
            with self.subTest(label):
                key = f"session-live-task-provisional-{index}:/tmp/work"
                agent, service = _build_agent()
                context = _context(key)
                request = _pending_request(key)
                agent._pending_requests[key] = [request]
                agent._get_formatter = lambda _context: _ToolcallFormatter()
                agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))
                before_result = {}
                tool_name = tool_block.name

                class _Client:
                    def receive_messages(self):
                        async def stream():
                            yield AssistantMessage(tool_block)
                            if compete:
                                _start_competing_activity(service, key)
                            yield TaskStartedMessage(
                                "live-task", tool_use_id="live-tool"
                            )
                            yield AssistantMessage(_bash("next-tool", "pwd"))
                            before_result["emitted"] = _visible_emits(agent)
                            before_result["activity"] = next(
                                activity
                                for activity in service.activities.active_for_runtime(
                                    "claude", key
                                )
                                if activity.id == "live-task"
                            )
                            yield ResultMessage("human reply", origin={"kind": "human"})

                        return stream()

                await agent._receive_messages(
                    _Client(),
                    "sess-live-task-provisional",
                    "/tmp/work",
                    context,
                    composite_key=key,
                )

                self.assertEqual(
                    before_result["emitted"],
                    [("toolcall", f"{tool_name}(sleep 60)")],
                )
                self.assertTrue(
                    before_result["activity"].metadata.get("provenance_pending")
                )
                self.assertIsNone(before_result["activity"].turn_id)
                self.assertIn(("toolcall", "Bash(pwd)"), _visible_emits(agent))
                self.assertIs(
                    agent.emit_result_message.await_args.kwargs["request"],
                    request,
                )

    async def test_steer_boundary_keeps_buffered_frames_for_the_human_result(self):
        post_steer_answer = AssistantMessage(
            _bash("post-steer-tool", "ls"),
            _block(TextBlock, text="answer after steer"),
        )
        cases = {
            "post-steer answer frame": (
                [post_steer_answer],
                [("toolcall", "Bash(ls)")],
            ),
            # The pre-steer foreground tool must not make the post-steer
            # Result look like a silent tool-only phase.
            "result without a post-steer frame": ([], []),
            # Competing output that finishes after the steer does not let a
            # later frame overtake the ones still held before it.
            "competition ends after the steer": (
                ["finish-competition", post_steer_answer],
                [("toolcall", "Bash(ls)")],
            ),
        }
        for index, (label, (post_steer, post_steer_emits)) in enumerate(cases.items()):
            with self.subTest(label):
                key = f"session-buffered-steer-{index}:/tmp/work"
                agent, service = _build_agent()
                context = _context(key)
                request = _pending_request(key)
                agent._pending_requests[key] = [request]
                agent._get_formatter = lambda _context: _ToolcallFormatter()
                agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))
                _start_competing_activity(service, key)
                receipt = agent._register_native_input(
                    key, "steered prompt", kind="steer"
                )
                receipt.state = "accepted"
                agent._advance_steering_generation(key)

                class _Client:
                    def receive_messages(self):
                        async def stream():
                            yield AssistantMessage(
                                _block(TextBlock, text="answer before steer"),
                                _bash("pre-steer-tool", "pwd"),
                            )
                            yield UserMessage("steered prompt")
                            for item in post_steer:
                                if item == "finish-competition":
                                    service.activities.complete(
                                        backend="claude",
                                        runtime_key=key,
                                        activity_id="background-task",
                                        status="completed",
                                    )
                                    continue
                                yield item
                            yield ResultMessage(
                                "answer after steer", origin={"kind": "human"}
                            )

                        return stream()

                await agent._receive_messages(
                    _Client(),
                    "sess-buffered-steer",
                    "/tmp/work",
                    context,
                    composite_key=key,
                )

                # Same order and shape the live path emits: the pre-steer text
                # closes its phase as a reply that does not end the Turn
                # (MESSAGE-DELIVERY-334: a completed phase is a ``result``).
                self.assertEqual(
                    _visible_emits(agent),
                    [
                        ("toolcall", "Bash(pwd)"),
                        ("result", "answer before steer"),
                        *post_steer_emits,
                    ],
                )
                presteer_output = next(
                    call.kwargs["output"]
                    for call in agent.controller.emit_agent_message.await_args_list
                    if call.args[1] == "result"
                )
                self.assertFalse(presteer_output.completes_turn)
                self.assertEqual(agent.emit_result_message.await_count, 1)
                self.assertEqual(
                    agent.emit_result_message.await_args.args[1],
                    "answer after steer",
                )
                self.assertIs(
                    agent.emit_result_message.await_args.kwargs["request"],
                    request,
                )
                self.assertFalse(agent._has_pending_requests(key))
                self.assertEqual(agent._buffered_assistant_messages.get(key), None)

    async def test_steer_boundary_frames_follow_a_detached_result(self):
        key = "session-buffered-steer-detached:/tmp/work"
        agent, service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        agent._get_formatter = lambda _context: _ToolcallFormatter()
        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))
        _start_competing_activity(service, key)
        receipt = agent._register_native_input(key, "steered prompt", kind="steer")
        receipt.state = "accepted"
        agent._advance_steering_generation(key)

        await agent._receive_messages(
            _client(
                [
                    AssistantMessage(
                        _block(TextBlock, text="detached before steer"),
                        _bash("pre-steer-tool", "pwd"),
                    ),
                    UserMessage("steered prompt"),
                    AssistantMessage(_block(TextBlock, text="detached after steer")),
                    ResultMessage(
                        "detached reply",
                        origin={"kind": "task-notification"},
                    ),
                ]
            ),
            "sess-buffered-steer-detached",
            "/tmp/work",
            context,
            composite_key=key,
        )

        # The boundary marker never turns detached frames into human output.
        self.assertEqual(_visible_emits(agent), [])
        self.assertEqual(agent.emit_result_message.await_count, 1)
        self.assertEqual(
            agent.emit_result_message.await_args.args[1],
            "detached after steer",
        )
        self.assertIsNone(agent.emit_result_message.await_args.kwargs.get("request"))
        self.assertIs(agent._pending_requests[key][0], request)

    async def test_activity_flush_defers_until_buffered_phase_has_terminal_owner(self):
        key = "session-provenance-flush-race:/tmp/work"
        agent, service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        agent.emit_result_message = _dispatcher_owned_emit(service)
        service.activities.start(
            backend="claude",
            runtime_key=key,
            session_id="sess-provenance-flush-race",
            activity_id="task-flush-race",
            kind="local_agent",
            turn_id="task-turn",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=key,
            activity_id="task-flush-race",
            status="completed",
            metadata={"summary": "background finished"},
            expects_output=True,
        )
        agent._buffered_assistant_messages[key] = [
            (
                AssistantMessage(
                    _block(TextBlock, text="ambiguous assistant phase"),
                ),
                agent._steering_generation(key),
            )
        ]

        should_retry = await agent._flush_completed_activity_outputs(key, context)

        self.assertTrue(should_retry)
        self.assertIs(agent._pending_requests[key][0], request)
        self.assertTrue(service.activities.has_completed_output("claude", key))
        agent.emit_result_message.assert_not_awaited()

        await agent._receive_messages(
            _client(
                [
                    ResultMessage("human reply", origin={"kind": "human"}),
                ]
            ),
            "sess-provenance-flush-race",
            "/tmp/work",
            context,
            composite_key=key,
        )

        self.assertFalse(agent._has_pending_requests(key))
        self.assertGreaterEqual(agent.emit_result_message.await_count, 1)
        self.assertIs(
            next(
                call.kwargs["request"]
                for call in agent.emit_result_message.await_args_list
                if call.kwargs.get("request") is request
            ),
            request,
        )
        self.assertFalse(service.activities.has_completed_output("claude", key))

    async def test_activity_flush_defers_without_assistant_frame_until_terminal_owner(self):
        key = "session-provenance-flush-without-assistant:/tmp/work"
        agent, service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        agent.emit_result_message = _dispatcher_owned_emit(service)
        service.activities.start(
            backend="claude",
            runtime_key=key,
            session_id="sess-provenance-flush-without-assistant",
            activity_id="task-flush-without-assistant",
            kind="local_agent",
            turn_id="task-turn",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=key,
            activity_id="task-flush-without-assistant",
            status="completed",
            metadata={"summary": "background finished"},
            expects_output=True,
        )

        should_retry = await agent._flush_completed_activity_outputs(key, context)

        self.assertTrue(should_retry)
        self.assertIn(key, agent._activity_provenance_barriers)
        self.assertIs(agent._pending_requests[key][0], request)
        self.assertTrue(service.activities.has_completed_output("claude", key))
        agent.emit_result_message.assert_not_awaited()

    async def test_buffered_assistant_replay_failure_still_settles_terminal_result(self):
        key = "session-buffered-replay-failure:/tmp/work"
        agent, service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))

        class _Formatter:
            format_assistant_message = Mock(side_effect=RuntimeError("replay failed"))

        agent._get_formatter = lambda _context: _Formatter()

        await agent._receive_messages(
            _client(
                [
                    TaskStartedMessage("task-replay-failure"),
                    AssistantMessage(
                        _block(TextBlock, text="buffered before terminal"),
                    ),
                    ResultMessage("human reply", origin={"kind": "human"}),
                ]
            ),
            "sess-buffered-replay-failure",
            "/tmp/work",
            context,
            composite_key=key,
        )

        self.assertFalse(agent._has_pending_requests(key))
        agent.emit_result_message.assert_awaited_once()
        self.assertIs(agent.emit_result_message.await_args.kwargs["request"], request)
        self.assertFalse(service.activities.has_completed_output("claude", key))

    async def test_multiple_task_completions_are_one_detached_delivery_batch(self):
        messages = [
            TaskStartedMessage("task-a"),
            TaskStartedMessage("task-b"),
            TaskNotificationMessage("task-a", "A finished"),
            TaskNotificationMessage("task-b", "B finished"),
            ResultMessage("combined background reply", origin={"kind": "task-notification"}),
        ]

        agent, _service, request = await self._receive(messages)

        self.assertEqual(agent.emit_result_message.await_count, 1)
        call = agent.emit_result_message.await_args
        self.assertIsNone(call.kwargs["request"])
        self.assertEqual(
            call.kwargs["output"].activity_ids,
            ("task-a", "task-b"),
        )
        self.assertTrue(call.kwargs["output"].detached)
        self.assertTrue(agent._has_pending_requests("session-provenance:/tmp/work"))
        self.assertIs(agent._pending_requests["session-provenance:/tmp/work"][0], request)

    async def test_assistant_after_detached_activity_flag_stays_detached(self):
        key = "session-live-detached-flag:/tmp/work"
        agent, service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        service.activities.start(
            backend="claude",
            runtime_key=key,
            session_id="sess-live-detached-flag",
            activity_id="task-live-detached",
            kind="local_agent",
            turn_id="origin-turn",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=key,
            activity_id="task-live-detached",
            status="completed",
            metadata={"summary": "background task finished"},
            expects_output=True,
        )
        activity = service.activities.claim_completed_output("claude", key)
        self.assertIsNotNone(activity)
        agent._retain_activity_output_record(key, [activity])
        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))

        assistant = AssistantMessage(
            _block(TextBlock, text="detached progress"),
        )
        await agent._receive_messages(
            _client(
                [
                    assistant,
                    ResultMessage(
                        "detached final",
                        origin={"kind": "task-notification"},
                    ),
                ]
            ),
            "sess-live-detached-flag",
            "/tmp/work",
            context,
            composite_key=key,
        )

        self.assertEqual(agent.emit_result_message.await_count, 1)
        self.assertEqual(
            agent.emit_result_message.await_args.args[1],
            "detached progress",
        )
        self.assertTrue(agent.emit_result_message.await_args.kwargs["output"].detached)
        self.assertNotIn("detached progress", agent._last_assistant_text.values())
        self.assertIs(agent._pending_requests[key][0], request)

    async def test_absent_and_unknown_origin_never_claim_a_human_turn_with_active_task(self):
        messages = [
            TaskStartedMessage("task-ambiguous"),
            ResultMessage("absent origin"),
            ResultMessage("unknown origin", origin={"kind": "mystery"}),
            ResultMessage("human reply", origin={"kind": "human"}),
        ]

        agent, _service, request = await self._receive(messages)

        self.assertEqual(agent.emit_result_message.await_count, 3)
        first, second, human = agent.emit_result_message.await_args_list
        self.assertIsNone(first.kwargs.get("request"))
        self.assertIsNone(second.kwargs.get("request"))
        self.assertTrue(first.kwargs["output"].detached)
        self.assertTrue(second.kwargs["output"].detached)
        self.assertIs(human.kwargs["request"], request)
        self.assertFalse(agent._has_pending_requests("session-provenance:/tmp/work"))

    async def test_terminal_task_without_output_keeps_phase_barrier_until_human_result(
        self,
    ):
        for status in ("failed", "stopped", "killed"):
            with self.subTest(status=status):
                key = f"session-no-output-{status}:/tmp/work"
                agent, _service = _build_agent()
                context = _context(key)
                request = _pending_request(key)
                agent._pending_requests[key] = [request]
                agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))
                terminal = TaskNotificationMessage("task-no-output", "not user text")
                terminal.status = status

                await agent._receive_messages(
                    _client(
                        [
                            TaskStartedMessage("task-no-output"),
                            terminal,
                            AssistantMessage(
                                _block(TextBlock, text="detached failure detail")
                            ),
                            ResultMessage("unclassified result"),
                            ResultMessage("human reply", origin={"kind": "human"}),
                        ]
                    ),
                    "sess-no-output",
                    "/tmp/work",
                    context,
                    composite_key=key,
                )

                human_calls = [
                    call
                    for call in agent.emit_result_message.await_args_list
                    if call.kwargs.get("request") is request
                ]
                self.assertEqual(len(human_calls), 1)
                self.assertEqual(human_calls[0].args[1], "human reply")

    async def test_terminal_provisional_activity_statuses_rebind_before_run_settlement(
        self,
    ):
        cases = [
            (mode, status)
            for mode in ("background", "foreground")
            for status in ("failed", "stopped", "killed", "completed")
        ]
        for mode, status in cases:
            with self.subTest(mode=mode, status=status):
                key = f"session-terminal-lineage-{mode}-{status}:/tmp/work"
                agent, service = _build_agent()
                context = _context(key)
                request = _pending_request(key)
                request.context.platform_specific.update(
                    {
                        "task_trigger_kind": "agent_run",
                        "task_execution_id": "human-run",
                        "accepted_agent_run_ids": ["human-run"],
                        "delivery_key_external": "human-delivery",
                    }
                )
                agent._pending_requests[key] = [request]
                agent._get_formatter = lambda _context: SimpleNamespace(
                    format_toolcall=lambda *_args, **_kwargs: "fixture tool",
                    format_toolcall_label=lambda *_args, **_kwargs: "fixture tool",
                    format_assistant_message=lambda parts: "\n".join(parts),
                )
                settle_activity = Mock()
                service.controller.scheduled_task_service = SimpleNamespace(
                    settle_activity_runs=settle_activity,
                )
                agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))
                # Competing output keeps this task provisional until the human
                # Result classifies its phase.
                _start_competing_activity(service, key)

                tool_input = {"command": "fixture"}
                if mode == "background":
                    tool_input["run_in_background"] = True
                tool = _block(
                    ToolUseBlock,
                    id=f"tool-{status}",
                    name="Bash",
                    input=tool_input,
                )
                started = TaskStartedMessage(
                    f"task-{status}",
                    tool_use_id=f"tool-{status}",
                )
                terminal = TaskNotificationMessage(
                    f"task-{status}",
                    "terminal fixture",
                )
                terminal.status = status

                await agent._receive_messages(
                    _client(
                        [
                            AssistantMessage(tool),
                            started,
                            terminal,
                            ResultMessage("human reply", origin={"kind": "human"}),
                        ]
                    ),
                    f"sess-terminal-lineage-{mode}-{status}",
                    "/tmp/work",
                    context,
                    composite_key=key,
                )

                # Receiver EOF also disconnects the competing Activity; only
                # the classified task carries the human lineage.
                settled = [
                    call.args[0]
                    for call in settle_activity.call_args_list
                    if call.args[0].id == f"task-{status}"
                ]
                if mode == "foreground":
                    # A foreground task is a step of the Turn: the agent may
                    # recover from it, so the Result owns the Run outcome.
                    self.assertEqual(settled, [])
                else:
                    [activity] = settled
                    self.assertEqual(activity.run_id, "human-run")
                    self.assertEqual(activity.turn_id, "human-turn")
                    self.assertEqual(
                        activity.metadata["delivery_key_external"],
                        "human-delivery",
                    )
                self.assertFalse(
                    service.activities.terminal_snapshots_for_runtime(
                        "claude",
                        key,
                    )
                )
                self.assertFalse(agent._has_pending_requests(key))

    async def test_detached_tool_output_cannot_replace_following_human_result(self):
        key = "session-detached-tool-before-human:/tmp/work"
        agent, service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        agent._get_formatter = lambda _context: SimpleNamespace(
            format_assistant_message=lambda parts: "\n".join(parts),
            format_toolcall=lambda *_args, **_kwargs: "fixture tool",
            format_toolcall_label=lambda *_args, **_kwargs: "fixture tool",
        )
        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))
        service.activities.start(
            backend="claude",
            runtime_key=key,
            session_id="sess-detached-tool-before-human",
            activity_id="background",
            kind="background_task",
            turn_id="old-turn",
        )

        await agent._receive_messages(
            _client(
                [
                    AssistantMessage(
                        _block(
                            ToolUseBlock,
                            id="detached-tool",
                            name="Bash",
                            input={"command": "fixture", "run_in_background": False},
                        )
                    ),
                    ResultMessage(
                        "background text",
                        origin={"kind": "task-notification"},
                    ),
                    ResultMessage("human reply", origin={"kind": "human"}),
                ]
            ),
            "sess-detached-tool-before-human",
            "/tmp/work",
            context,
            composite_key=key,
        )

        human_calls = [
            call
            for call in agent.emit_result_message.await_args_list
            if call.kwargs.get("request") is request
        ]
        self.assertEqual(len(human_calls), 1)
        self.assertEqual(human_calls[0].args[1], "human reply")

    async def test_ambiguous_task_started_does_not_copy_human_harness_attribution(self):
        key = "session-ambiguous-harness:/tmp/work"
        agent, service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        request.context.platform_specific.update(
            {
                "task_trigger_kind": "agent_run",
                "task_execution_id": "human-run",
                "accepted_agent_run_ids": ["human-run", "accepted-run"],
                "delivery_key_external": "human-delivery",
            }
        )
        agent._pending_requests[key] = [request]
        agent.emit_result_message = _dispatcher_owned_emit(service)

        await agent._receive_messages(
            _client(
                [
                    TaskStartedMessage("task-ambiguous-harness"),
                    TaskNotificationMessage(
                        "task-ambiguous-harness",
                        "background finished",
                    ),
                    ResultMessage(
                        "background reply",
                        origin={"kind": "task-notification"},
                    ),
                ]
            ),
            "sess-ambiguous-harness",
            "/tmp/work",
            context,
            composite_key=key,
        )

        self.assertEqual(agent.emit_result_message.await_count, 1)
        output = agent.emit_result_message.await_args.kwargs["output"]
        self.assertTrue(output.detached)
        self.assertEqual(output.run_ids, ())
        self.assertIsNone(output.metadata["turn_id"])
        self.assertTrue(agent._has_pending_requests(key))
        self.assertIs(agent._pending_requests[key][0], request)

    async def test_buffered_background_task_stays_provisional_until_detached_result(self):
        key = "session-buffered-background-provisional:/tmp/work"
        agent, service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        request.context.platform_specific.update(
            {
                "task_trigger_kind": "agent_run",
                "task_execution_id": "human-run",
                "accepted_agent_run_ids": ["human-run"],
                "delivery_key_external": "human-delivery",
            }
        )
        agent._pending_requests[key] = [request]
        agent.emit_result_message = _dispatcher_owned_emit(service)
        service.activities.start(
            backend="claude",
            runtime_key=key,
            session_id="sess-buffered-background-provisional",
            activity_id="older-background",
            kind="local_agent",
            turn_id="older-turn",
        )

        await agent._receive_messages(
            _client(
                [
                    AssistantMessage(
                        _block(
                            ToolUseBlock,
                            id="background-tool",
                            name="Agent",
                            input={
                                "description": "run detached work",
                                "run_in_background": True,
                            },
                        )
                    ),
                    TaskStartedMessage(
                        "task-buffered-background",
                        tool_use_id="background-tool",
                    ),
                    TaskNotificationMessage(
                        "task-buffered-background",
                        "background finished",
                    ),
                    ResultMessage(
                        "background reply",
                        origin={"kind": "task-notification"},
                    ),
                ]
            ),
            "sess-buffered-background-provisional",
            "/tmp/work",
            context,
            composite_key=key,
        )

        self.assertEqual(agent.emit_result_message.await_count, 1)
        output = agent.emit_result_message.await_args.kwargs["output"]
        self.assertTrue(output.detached)
        self.assertEqual(output.run_ids, ())
        self.assertEqual(output.activity_ids, ("task-buffered-background",))
        self.assertIsNone(output.metadata["turn_id"])
        self.assertTrue(agent._has_pending_requests(key))

    async def test_write_fence_rejects_replaced_or_stopping_client_before_native_write(self):
        key = "session-write-fence:/tmp/work"
        agent, _service = _build_agent()
        context = SimpleNamespace(platform_specific={})
        set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
        old_client = SimpleNamespace(query=AsyncMock())
        replacement = SimpleNamespace()
        agent.claude_sessions[key] = replacement

        with self.assertRaises(ClaudeInputNotSentError):
            await agent._write_human_query(old_client, key, "hello", context)

        old_client.query.assert_not_awaited()
        self.assertIs(backend_dispatch_attempted(context), False)

        agent.claude_sessions[key] = old_client
        agent._steering_closing_keys().add(key)
        with self.assertRaises(ClaudeInputNotSentError):
            await agent._write_human_query(old_client, key, "stop race", context)
        old_client.query.assert_not_awaited()
        self.assertIs(backend_dispatch_attempted(context), False)

    async def test_native_transport_failure_is_attempted_not_definitely_unsent(self):
        key = "session-write-attempt:/tmp/work"
        agent, _service = _build_agent()
        context = SimpleNamespace(platform_specific={})
        set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
        client = SimpleNamespace(
            query=AsyncMock(side_effect=RuntimeError("transport failed"))
        )
        agent.claude_sessions[key] = client

        with self.assertRaisesRegex(RuntimeError, "transport failed"):
            await agent._write_human_query(client, key, "hello", context)

        self.assertIs(backend_dispatch_attempted(context), True)
        self.assertEqual(prewrite_failure_evidence(context), {})

    async def test_buffered_failure_after_steer_is_suppressed_and_does_not_pop_new_turn(self):
        key = "session-buffered-failure-steer:/tmp/work"
        agent, _service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        agent._get_formatter = lambda _context: None
        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))

        failure_seen = asyncio.Event()
        release_result = asyncio.Event()

        class _Client:
            def receive_messages(self):
                async def _iterate():
                    yield TaskStartedMessage("task-failure-steer")
                    yield _failure_assistant()
                    failure_seen.set()
                    await release_result.wait()
                    yield ResultMessage("steered result", origin={"kind": "human"})

                return _iterate()

        steer_receipt = SimpleNamespace(
            kind="steer",
            state="accepted",
            text="continue",
        )
        agent._native_input_receipt_map()[key] = [steer_receipt]

        receiver = asyncio.create_task(
            agent._receive_messages(
                _Client(),
                "sess-buffered-failure-steer",
                "/tmp/work",
                context,
                composite_key=key,
            )
        )
        await asyncio.wait_for(failure_seen.wait(), timeout=1)
        agent._advance_steering_generation(key)
        release_result.set()
        await receiver

        self.assertFalse(agent.emit_result_message.await_args_list)
        self.assertIs(agent._pending_requests[key][0], request)
        # The paired human Result consumes the suppression marker without
        # settling/popping the still-current request.
        self.assertNotIn(key, agent._suppressed_synthetic_results)
        self.assertNotIn(key, agent._suppressed_synthetic_error_text)
        self.assertNotIn(key, agent._native_input_receipts)

    async def test_buffered_failure_after_stop_is_ignored_without_failure_settlement(self):
        key = "session-buffered-failure-stop:/tmp/work"
        agent, _service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))
        agent._steering_closing_keys().add(key)

        await agent._receive_messages(
            _client(
                [
                    TaskStartedMessage("task-failure-stop"),
                    _failure_assistant(),
                    ResultMessage("stopped", origin={"kind": "human"}),
                ]
            ),
            "sess-buffered-failure-stop",
            "/tmp/work",
            context,
            composite_key=key,
        )

        agent.emit_result_message.assert_not_awaited()
        self.assertIs(agent._pending_requests[key][0], request)

    async def test_eof_replays_buffered_failure_before_human_fallback_and_detached_flush(self):
        key = "session-buffered-failure-eof:/tmp/work"
        agent, service = _build_agent()
        agent._handle_receiver_eof = ClaudeAgent._handle_receiver_eof.__get__(agent)
        agent._handle_assistant_terminal_failure = (
            ClaudeAgent._handle_assistant_terminal_failure.__get__(agent)
        )
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        agent.controller.emit_agent_message = _dispatcher_owned_emit(service)
        agent.record_model_hub_native_failure = AsyncMock()
        agent.controller.agent_auth_service = SimpleNamespace(
            maybe_emit_auth_recovery_message=AsyncMock(return_value=False),
        )
        service.activities.start(
            backend="claude",
            runtime_key=key,
            session_id="sess-buffered-failure-eof",
            activity_id="task-buffered-failure-eof",
            kind="local_agent",
            turn_id="task-turn",
        )
        client = _client(
            [
                TaskStartedMessage("task-buffered-failure-eof"),
                TaskNotificationMessage(
                    "task-buffered-failure-eof",
                    "background finished",
                ),
                _failure_assistant("backend exploded"),
            ]
        )
        client._transport = SimpleNamespace(_process=SimpleNamespace(returncode=None))
        agent.controller.claude_sessions[key] = client
        await agent._receive_messages(
            client,
            "sess-buffered-failure-eof",
            "/tmp/work",
            context,
            composite_key=key,
        )

        event_types = [
            call.args[1]
            for call in agent.controller.emit_agent_message.await_args_list
        ]
        self.assertEqual(event_types, ["notify", "result", "result"])
        self.assertIn(
            "backend exploded",
            agent.controller.emit_agent_message.await_args_list[1].kwargs[
                "terminal_error"
            ],
        )
        self.assertTrue(
            agent.controller.emit_agent_message.await_args_list[2]
            .kwargs["output"]
            .detached
        )
        self.assertFalse(service.activities.has_completed_output("claude", key))

    async def test_receiver_error_replays_buffered_failure_before_detached_flush(self):
        key = "session-buffered-failure-error:/tmp/work"
        agent, service = _build_agent()
        agent._handle_receiver_eof = ClaudeAgent._handle_receiver_eof.__get__(agent)
        agent._handle_receiver_exception = ClaudeAgent._handle_receiver_exception.__get__(
            agent
        )
        agent._handle_assistant_terminal_failure = (
            ClaudeAgent._handle_assistant_terminal_failure.__get__(agent)
        )
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        agent.controller.emit_agent_message = _dispatcher_owned_emit(service)
        agent.record_model_hub_native_failure = AsyncMock()
        agent.controller.agent_auth_service = SimpleNamespace(
            maybe_emit_auth_recovery_message=AsyncMock(return_value=False),
        )
        agent.session_handler.handle_session_error = AsyncMock(return_value=False)
        cleanup_lock_states = []

        async def cleanup_session(*_args, **_kwargs):
            cleanup_lock_states.append(agent._steering_lock(key).locked())

        agent.session_handler.cleanup_session = AsyncMock(
            side_effect=cleanup_session,
        )
        service.activities.start(
            backend="claude",
            runtime_key=key,
            session_id="sess-buffered-failure-error",
            activity_id="task-buffered-failure-error",
            kind="local_agent",
            turn_id="task-turn",
        )

        class _FailingClient:
            def receive_messages(self):
                async def _iterate():
                    yield TaskStartedMessage("task-buffered-failure-error")
                    yield TaskNotificationMessage(
                        "task-buffered-failure-error",
                        "background finished",
                    )
                    yield _failure_assistant("backend exploded")
                    raise RuntimeError("receiver disconnected")

                return _iterate()

        await agent._receive_messages(
            _FailingClient(),
            "sess-buffered-failure-error",
            "/tmp/work",
            context,
            composite_key=key,
        )

        event_types = [
            call.args[1]
            for call in agent.controller.emit_agent_message.await_args_list
        ]
        self.assertEqual(event_types, ["notify", "result", "result"])
        self.assertIn(
            "backend exploded",
            agent.controller.emit_agent_message.await_args_list[1].kwargs[
                "terminal_error"
            ],
        )
        self.assertTrue(
            agent.controller.emit_agent_message.await_args_list[2]
            .kwargs["output"]
            .detached
        )
        self.assertFalse(service.activities.has_completed_output("claude", key))
        agent.session_handler.handle_session_error.assert_not_awaited()
        agent.session_handler.cleanup_session.assert_awaited_once()
        self.assertEqual(cleanup_lock_states, [False])

    async def test_receiver_error_contains_buffered_failure_replay_exception(self):
        key = "session-buffered-failure-replay-error:/tmp/work"
        agent, _service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        agent.controller.agent_auth_service = SimpleNamespace(
            maybe_emit_auth_recovery_message=AsyncMock(return_value=False),
        )
        agent.session_handler.handle_session_error = AsyncMock(return_value=True)
        agent.record_model_hub_native_failure = AsyncMock()
        agent._emit_no_result_settlement = AsyncMock()
        agent._release_service_runtime_turn = Mock()
        agent._process_assistant_terminal_frame = AsyncMock(
            side_effect=RuntimeError("replay emit failed"),
        )

        class _FailingClient:
            def receive_messages(self):
                async def _iterate():
                    yield TaskStartedMessage("task-replay-error")
                    yield _failure_assistant("backend exploded")
                    raise RuntimeError("receiver disconnected")

                return _iterate()

        await agent._receive_messages(
            _FailingClient(),
            "sess-buffered-failure-replay-error",
            "/tmp/work",
            context,
            composite_key=key,
        )

        agent.session_handler.handle_session_error.assert_awaited_once()
        agent._emit_no_result_settlement.assert_awaited_once()
        agent._release_service_runtime_turn.assert_called_once_with(context)

    async def test_eof_closes_write_admission_before_buffered_failure_replay(self):
        key = "session-eof-write-fence:/tmp/work"
        agent, _service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        replay_started = asyncio.Event()
        release_replay = asyncio.Event()
        eof_entered = asyncio.Event()
        release_eof = asyncio.Event()
        client = SimpleNamespace(query=AsyncMock())
        agent.claude_sessions[key] = client

        async def hold_eof(*_args, **_kwargs):
            eof_entered.set()
            await release_eof.wait()

        agent._handle_receiver_eof = AsyncMock(side_effect=hold_eof)

        async def replay_failure(*_args, **_kwargs):
            replay_started.set()
            await release_replay.wait()
            return "failure"

        agent._process_assistant_terminal_frame = replay_failure

        receiver_client = _client(
            [
                TaskStartedMessage("task-eof-write-fence"),
                _failure_assistant("backend exploded"),
            ]
        )
        client.receive_messages = receiver_client.receive_messages
        receiver = asyncio.create_task(
            agent._receive_messages(
                client,
                "sess-eof-write-fence",
                "/tmp/work",
                context,
                composite_key=key,
            )
        )
        await asyncio.wait_for(replay_started.wait(), timeout=1)
        self.assertIn(key, agent._steering_closing_keys())

        async def fenced_write():
            async with agent._steering_lock(key):
                await agent._write_human_query(
                    client,
                    key,
                    "new input",
                    context,
                )

        write = asyncio.create_task(fenced_write())
        release_replay.set()
        await asyncio.wait_for(eof_entered.wait(), timeout=1)
        with self.assertRaises(ClaudeInputNotSentError):
            await asyncio.wait_for(write, timeout=1)

        release_eof.set()
        await receiver

    async def test_receiver_error_closes_write_admission_before_replay(self):
        key = "session-error-write-fence:/tmp/work"
        agent, _service = _build_agent()
        context = _context(key)
        replay_started = asyncio.Event()
        release_replay = asyncio.Event()
        client = SimpleNamespace(query=AsyncMock())
        agent.claude_sessions[key] = client

        async def replay_failure(*_args, **_kwargs):
            replay_started.set()
            await release_replay.wait()
            return None

        agent._replay_buffered_terminal_failures = replay_failure
        agent._handle_receiver_exception = AsyncMock()
        receiver_client = _failing_client(
            [
                TaskStartedMessage("task-error-write-fence"),
                _failure_assistant("backend exploded"),
            ],
            RuntimeError("receiver disconnected"),
        )
        client.receive_messages = receiver_client.receive_messages
        receiver = asyncio.create_task(
            agent._receive_messages(
                client,
                "sess-error-write-fence",
                "/tmp/work",
                context,
                composite_key=key,
            )
        )
        await asyncio.wait_for(replay_started.wait(), timeout=1)
        self.assertIn(key, agent._steering_closing_keys())

        async def fenced_write():
            async with agent._steering_lock(key):
                await agent._write_human_query(
                    client,
                    key,
                    "new input",
                    context,
                )

        write = asyncio.create_task(fenced_write())
        with self.assertRaises(ClaudeInputNotSentError):
            await asyncio.wait_for(write, timeout=1)
        self.assertFalse(client.query.await_count)
        release_replay.set()
        await receiver

    async def test_primary_write_and_stop_share_the_native_write_fence(self):
        key = "session-primary-stop-fence:/tmp/work"
        agent, _service = _build_agent()
        query_started = asyncio.Event()
        release_query = asyncio.Event()
        interrupt_called = asyncio.Event()

        class _Client:
            _vibe_runtime_base_session_id = "sess-primary-stop-fence"
            _vibe_runtime_session_key = key

            async def query(self, _messages, *, session_id):
                self.assert_session_id = session_id
                query_started.set()
                await release_query.wait()

            async def interrupt(self):
                interrupt_called.set()

            async def disconnect(self):
                return None

            def receive_messages(self):
                async def _iterate():
                    await asyncio.Future()
                    yield None

                return _iterate()

        client = _Client()
        agent.claude_sessions[key] = client
        receiver_task = asyncio.create_task(asyncio.Event().wait())
        agent.receiver_tasks[key] = receiver_task
        agent.session_handler.get_or_create_claude_session = AsyncMock(
            return_value=client,
        )
        agent.session_handler.mark_session_active = Mock()
        agent._prepare_message_with_files = lambda request: request.message
        agent._delete_ack = AsyncMock()
        agent.mark_runtime_turn_started = Mock()
        context = _context(key)
        request = SimpleNamespace(
            context=context,
            message="primary input",
            working_path="/tmp/work",
            base_session_id="sess-primary-stop-fence",
            composite_session_id=key,
            session_key="session-key",
            subagent_name=None,
            subagent_model=None,
            subagent_reasoning_effort=None,
            vibe_agent_model=None,
            vibe_agent_reasoning_effort=None,
            vibe_agent_system_prompt=None,
            input_metadata=None,
            ack_message_id=None,
            ack_reaction_message_id=None,
            ack_reaction_emoji=None,
            files=None,
        )
        stop_request = SimpleNamespace(
            context=_context(key, turn_token="stop-turn"),
            composite_session_id=key,
            stop_failure_reason=None,
        )

        primary_task = asyncio.create_task(agent.handle_message(request))
        await asyncio.wait_for(query_started.wait(), timeout=1)
        stop_task = asyncio.create_task(agent.handle_stop(stop_request))
        await asyncio.sleep(0)
        self.assertFalse(interrupt_called.is_set())

        release_query.set()
        await primary_task
        self.assertTrue(await asyncio.wait_for(stop_task, timeout=1))
        self.assertTrue(interrupt_called.is_set())
        receiver_task.cancel()
        await asyncio.gather(receiver_task, return_exceptions=True)

    async def test_stop_wins_before_write_without_duplicate_prewrite_settlement(self):
        await self._assert_stop_before_write("lock")

    async def test_stop_during_subscription_lookup_owns_the_only_settlement(self):
        for phase in ("server_info", "settings"):
            with self.subTest(phase=phase):
                await self._assert_stop_before_write(phase)

    async def _assert_stop_before_write(self, phase):
        key = "session-stop-before-write:/tmp/work"
        agent, _service = _build_agent()
        agent.session_handler.handle_session_error = AsyncMock()
        agent._remove_ack_reaction = AsyncMock()
        agent._delete_ack = AsyncMock()
        agent._prepare_message_with_files = lambda request: request.message
        agent.mark_runtime_turn_started = Mock()

        class _Client:
            _vibe_runtime_base_session_id = "sess-stop-before-write"
            _vibe_runtime_session_key = key

            def __init__(self):
                self.query = AsyncMock()
                self.interrupt_called = False

            async def interrupt(self):
                self.interrupt_called = True

            async def disconnect(self):
                return None

        client = _Client()
        agent.claude_sessions[key] = client
        receiver_task = asyncio.create_task(asyncio.Event().wait())
        agent.receiver_tasks[key] = receiver_task
        agent.session_handler.get_or_create_claude_session = AsyncMock(
            return_value=client,
        )
        context = _context(key)
        set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
        request = SimpleNamespace(
            context=context,
            message="input stopped before write",
            working_path="/tmp/work",
            base_session_id="sess-stop-before-write",
            composite_session_id=key,
            session_key="session-key",
            subagent_name=None,
            subagent_model=None,
            subagent_reasoning_effort=None,
            vibe_agent_model=None,
            vibe_agent_reasoning_effort=None,
            vibe_agent_system_prompt=None,
            input_metadata=None,
            ack_message_id=None,
            ack_reaction_message_id=None,
            ack_reaction_emoji=None,
            files=None,
        )
        stop_request = SimpleNamespace(
            context=_context(key, turn_token="stop-turn"),
            composite_session_id=key,
            stop_failure_reason=None,
        )

        if phase == "lock":
            admission = agent._steering_lock(key)
            await admission.acquire()
            stop_task = asyncio.create_task(agent.handle_stop(stop_request))
            await asyncio.sleep(0)
            primary_task = asyncio.create_task(agent.handle_message(request))
            await asyncio.sleep(0)
            admission.release()
            self.assertTrue(await asyncio.wait_for(stop_task, timeout=1))
            await asyncio.wait_for(primary_task, timeout=1)
        else:
            import threading
            from unittest.mock import patch

            entered, resume = asyncio.Event(), asyncio.Event()
            loop, release_reader = asyncio.get_running_loop(), threading.Event()

            async def server_info():
                if phase == "server_info":
                    entered.set()
                    await resume.wait()
                return {"account": {"email": "person@example.invalid", "organization": "fixture",
                                    "apiProvider": "firstParty", "subscriptionType": "Claude Max"}}

            def settings(*args, **kwargs):
                loop.call_soon_threadsafe(entered.set)
                release_reader.wait(timeout=3)
                return {}, {}

            async def detach(runtime_key, *args, expected_client=None, **kwargs):
                if expected_client is None or agent.claude_sessions.get(runtime_key) is expected_client:
                    agent.claude_sessions.pop(runtime_key, None)

            client.get_server_info = server_info
            agent._cleanup_runtime_session = detach
            with patch("core.handlers.direct_inventory_identity.claude_picker_environment", settings):
                primary_task = asyncio.create_task(agent.handle_message(request))
                try:
                    await asyncio.wait_for(entered.wait(), timeout=1)
                    self.assertTrue(await asyncio.wait_for(agent.handle_stop(stop_request), timeout=1))
                    self.assertNotIn(key, agent.claude_sessions)
                finally:
                    release_reader.set()
                    resume.set()
                await asyncio.wait_for(primary_task, timeout=1)

        client.query.assert_not_awaited()
        self.assertTrue(client.interrupt_called)
        self.assertIs(backend_dispatch_attempted(context), False)
        self.assertEqual(
            prewrite_failure_evidence(context),
            {
                "reason": "claude_runtime_changed_before_write",
                "requires_explicit_retry": True,
            },
        )
        agent.session_handler.handle_session_error.assert_not_awaited()
        # The only terminal emit is Stop's authoritative silent settlement.
        self.assertEqual(agent.controller.emit_agent_message.await_count, 1)
        self.assertEqual(
            agent.controller.emit_agent_message.await_args.kwargs["level"],
            "silent",
        )
        receiver_task.cancel()
        await asyncio.gather(receiver_task, return_exceptions=True)

    async def test_generation_retirement_waits_for_write_without_lock_cycle(self):
        key = "session-generation-eviction-watchdog:/tmp/work"
        agent, _service = _build_agent()
        query_started = asyncio.Event()
        release_query = asyncio.Event()
        generation_lock = asyncio.Lock()

        class _Client:
            async def query(self, _messages, *, session_id):
                query_started.set()
                await release_query.wait()

            async def disconnect(self):
                return None

        client = _Client()
        agent.claude_sessions[key] = client
        agent._pending_requests[key] = [_pending_request(key)]
        agent.session_handler._claude_runtime_generation_lock = (
            lambda _key: generation_lock
        )
        cleanup_session = AsyncMock()
        agent.session_handler._cleanup_session_locked = cleanup_session

        async def _primary_write():
            async with agent._steering_lock(key):
                await agent._write_human_query(
                    client,
                    key,
                    "primary input",
                    _context(key),
                )

        await generation_lock.acquire()
        writer = asyncio.create_task(_primary_write())
        await asyncio.wait_for(query_started.wait(), timeout=1)
        eviction = asyncio.create_task(
            agent.force_cleanup_stuck_active_session(
                key,
                runtime_lock_held=True,
            )
        )
        await asyncio.sleep(0)
        self.assertFalse(eviction.done())
        cleanup_session.assert_not_awaited()

        release_query.set()
        await writer
        await asyncio.wait_for(eviction, timeout=1)
        cleanup_session.assert_awaited_once()
        self.assertTrue(generation_lock.locked())
        generation_lock.release()

    async def test_handle_message_persists_definitely_unsent_input_recovery_evidence(self):
        key = "session-unsent-recovery:/tmp/work"
        agent, _service = _build_agent()
        context = _context(key)
        set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
        old_client = SimpleNamespace(query=AsyncMock())
        agent.claude_sessions[key] = SimpleNamespace()
        agent.session_handler.get_or_create_claude_session = AsyncMock(
            return_value=old_client
        )
        agent.session_handler.handle_session_error = AsyncMock(return_value=True)
        agent._prepare_message_with_files = lambda request: request.message
        agent._delete_ack = AsyncMock()
        agent._remove_ack_reaction = AsyncMock()
        request = SimpleNamespace(
            context=context,
            message="retry me",
            working_path="/tmp/work",
            base_session_id="sess-unsent-recovery",
            composite_session_id=key,
            session_key="session-key",
            subagent_name=None,
            subagent_model=None,
            subagent_reasoning_effort=None,
            vibe_agent_model="claude-fixture",
            input_metadata=None,
            ack_message_id=None,
            ack_reaction_message_id=None,
            ack_reaction_emoji=None,
            files=None,
        )

        await agent.handle_message(request)

        old_client.query.assert_not_awaited()
        self.assertIs(backend_dispatch_attempted(context), False)
        self.assertEqual(
            prewrite_failure_evidence(context),
            {
                "reason": "claude_runtime_changed_before_write",
                "requires_explicit_retry": True,
            },
        )
        self.assertFalse(agent._has_pending_requests(key))
        agent.controller.emit_agent_message.assert_awaited()

    async def test_stop_owned_result_during_reaction_cleanup_cannot_emit(self):
        key = "session-stop-reaction-cleanup:/tmp/work"
        agent, _service = _build_agent()
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))
        cleanup_entered = asyncio.Event()
        release_cleanup = asyncio.Event()

        async def hold_reaction(*_args, **_kwargs):
            cleanup_entered.set()
            await release_cleanup.wait()

        agent._remove_specific_pending_reaction = hold_reaction
        agent._remove_ack_reaction = AsyncMock()
        agent._cleanup_runtime_session = AsyncMock()
        client = SimpleNamespace(interrupt=AsyncMock())
        agent.claude_sessions[key] = client
        stop_request = SimpleNamespace(
            context=_context(key),
            composite_session_id=key,
            stop_failure_reason=None,
        )

        stop = asyncio.create_task(agent.handle_stop(stop_request))
        try:
            await asyncio.wait_for(cleanup_entered.wait(), timeout=1)
            self.assertNotIn(key, agent._pending_requests)
            await agent._receive_messages(
                _client([ResultMessage("late human result", origin={"kind": "human"})]),
                "sess-stop-reaction-cleanup",
                "/tmp/work",
                _context(key),
                composite_key=key,
            )
        finally:
            release_cleanup.set()
            self.assertTrue(await asyncio.wait_for(stop, timeout=1))

        agent.emit_result_message.assert_not_awaited()
        terminal = [
            call
            for call in agent.controller.emit_agent_message.await_args_list
            if len(call.args) > 1 and call.args[1] == "result"
        ]
        self.assertEqual(len(terminal), 1)
        self.assertEqual(terminal[0].kwargs["level"], "silent")

    async def test_stop_owned_prewrite_keeps_agent_service_gate_until_cleanup(self):
        key = "session-stop-service-gate:/tmp/work"
        agent, service = _build_agent()
        agent._prepare_message_with_files = lambda request: request.message
        agent._delete_ack = AsyncMock()
        agent._remove_ack_reaction = AsyncMock()
        agent.session_handler.get_or_create_claude_session = AsyncMock()
        agent.session_handler.handle_session_error = AsyncMock(return_value=True)
        cleanup_entered = asyncio.Event()
        release_cleanup = asyncio.Event()
        query_started = asyncio.Event()

        class _Client:
            _vibe_runtime_base_session_id = "sess-stop-service-gate"
            _vibe_runtime_session_key = key

            async def query(self, *_args, **_kwargs):
                query_started.set()

            async def interrupt(self):
                return None

            async def disconnect(self):
                return None

            def receive_messages(self):
                async def _iterate():
                    if False:
                        yield None

                return _iterate()

        client = _Client()
        agent.claude_sessions[key] = client

        async def get_client(*_args, **_kwargs):
            agent.claude_sessions[key] = client
            return client

        agent.session_handler.get_or_create_claude_session.side_effect = get_client

        original_cleanup = agent._cleanup_runtime_session
        async def hold_cleanup(*_args, **_kwargs):
            cleanup_entered.set()
            await release_cleanup.wait()
            await original_cleanup(*_args, **_kwargs)

        agent._cleanup_runtime_session = hold_cleanup

        async def settle_stop(context, *_args, **_kwargs):
            service.release_runtime_turn(context)

        agent.controller.emit_agent_message = AsyncMock(side_effect=settle_stop)
        admission = agent._steering_lock(key)
        await admission.acquire()

        def _request(text: str):
            return SimpleNamespace(
                context=_context(key, turn_token=text),
                message=text,
                working_path="/tmp/work",
                base_session_id="sess-stop-service-gate",
                composite_session_id=key,
                session_key="session-key",
                subagent_name=None,
                subagent_model=None,
                subagent_reasoning_effort=None,
                vibe_agent_model="claude-fixture",
                vibe_agent_reasoning_effort=None,
                vibe_agent_system_prompt=None,
                input_metadata=None,
                ack_message_id=None,
                ack_reaction_message_id=None,
                ack_reaction_emoji=None,
                files=None,
            )

        stop_request = SimpleNamespace(
            context=_context(key, turn_token="stop"),
            composite_session_id=key,
            stop_failure_reason=None,
        )
        stop = asyncio.create_task(service.handle_stop("claude", stop_request))
        await asyncio.sleep(0)
        primary = asyncio.create_task(service.handle_message("claude", _request("primary")))
        await asyncio.sleep(0)
        gate = service._get_turn_gate(key)
        service._stamp_runtime_turn(stop_request, key, gate.token)
        admission.release()

        await asyncio.wait_for(cleanup_entered.wait(), timeout=1)
        successor_request = _request("successor")
        successor = asyncio.create_task(
            service.handle_message("claude", successor_request)
        )
        await asyncio.sleep(0)
        self.assertFalse(query_started.is_set())
        self.assertTrue(gate.lock.locked())

        release_cleanup.set()
        await asyncio.wait_for(stop, timeout=1)
        await asyncio.wait_for(query_started.wait(), timeout=1)
        primary_result = await asyncio.wait_for(primary, timeout=1)
        self.assertIsNone(primary_result)
        await asyncio.wait_for(successor, timeout=1)
        self.assertTrue(gate.lock.locked())
        service.release_runtime_turn(successor_request.context)
        self.assertFalse(gate.lock.locked())

    async def test_provenance_persistence_failure_still_settles_terminal_result(self):
        key = "session-provenance-persistence-failure:/tmp/work"
        agent, service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))
        service.activities.classify_provisional_provenance = Mock(
            side_effect=RuntimeError("activity store unavailable")
        )
        _start_competing_activity(service, key)

        await agent._receive_messages(
            _client(
                [
                    AssistantMessage(
                        _block(
                            ToolUseBlock,
                            id="tool-persistence-failure",
                            name="Bash",
                            input={"command": "fixture"},
                        )
                    ),
                    TaskStartedMessage(
                        "task-persistence-failure",
                        tool_use_id="tool-persistence-failure",
                    ),
                    ResultMessage("human reply", origin={"kind": "human"}),
                ]
            ),
            "sess-provenance-persistence-failure",
            "/tmp/work",
            context,
            composite_key=key,
        )

        agent.emit_result_message.assert_awaited_once()
        self.assertIs(agent.emit_result_message.await_args.kwargs["request"], request)
        self.assertFalse(agent._has_pending_requests(key))
        self.assertEqual(
            agent._provenance_recovery_evidence[key]["owner"],
            "human",
        )
        self.assertEqual(
            agent._provenance_recovery_evidence[key]["activity_ids"],
            ("task-persistence-failure",),
        )

    async def test_detached_synthetic_owner_releases_before_next_human_admission(self):
        key = "session-synthetic-detached-release:/tmp/work"
        agent, service = _build_agent()
        context = _context(key)
        agent.emit_result_message = _dispatcher_owned_emit(service)

        await agent._receive_messages(
            _client(
                [
                    AssistantMessage(_block(TextBlock, text="detached progress")),
                    ResultMessage(
                        "detached completion",
                        origin={"kind": "task-notification"},
                    ),
                ]
            ),
            "sess-synthetic-detached-release",
            "/tmp/work",
            context,
            composite_key=key,
        )

        self.assertFalse(agent._has_pending_requests(key))
        self.assertNotIn(key, agent._synthetic_pending_owners)
        gate = service._get_turn_gate(key)
        self.assertFalse(gate.lock.locked())
        self.assertTrue(agent.emit_result_message.await_args.kwargs["output"].detached)

        next_context = _context(key, turn_token="next-human")
        next_token = await service.begin_agent_initiated_turn(
            "claude",
            next_context,
            key,
        )
        self.assertTrue(next_token)
        service.release_runtime_turn(next_context)

    async def test_injected_turn_result_retires_its_unbuffered_assistant_text(self):
        """HFR-488: a peer turn's reply is delivered once, never replayed as narration."""

        reply = "Reply to the peer.\n\n---\n[Check] | [Skip]"
        # An empty Result body still delivers the phase's Assistant text.
        for result_body in (reply, ""):
            with self.subTest(result_body=result_body):
                key = "session-injected-reply:/tmp/work"
                agent, service = _build_agent()
                agent._get_formatter = lambda _context: _ToolcallFormatter()
                context = _context(key)
                agent.emit_result_message = _dispatcher_owned_emit(service)

                await agent._receive_messages(
                    _client(
                        [
                            UserMessage("peer message", origin={"kind": "peer"}),
                            AssistantMessage(_block(TextBlock, text=reply)),
                            ResultMessage(result_body, origin={"kind": "peer"}),
                            UserMessage("second peer message", origin={"kind": "peer"}),
                            AssistantMessage(_block(TextBlock, text="second reply")),
                            ResultMessage("second reply", origin={"kind": "peer"}),
                        ]
                    ),
                    "sess-injected-reply",
                    "/tmp/work",
                    context,
                    composite_key=key,
                )

                self.assertEqual(
                    [call.args[1] for call in agent.emit_result_message.await_args_list],
                    [reply, "second reply"],
                )
                self.assertNotIn(("assistant", reply), _visible_emits(agent))
                self.assertNotIn(key, agent._last_assistant_text)

    async def test_detached_synthetic_delivery_retries_with_same_output_identity(self):
        key = "session-synthetic-detached-retry:/tmp/work"
        agent, service = _build_agent()
        context = _context(key)
        attempts = []

        async def emit_with_one_transient_failure(*_args, **kwargs):
            attempts.append(kwargs["output"])
            if len(attempts) == 1:
                raise RuntimeError("temporary delivery failure")
            return DeliveryReceipt("message-id")

        agent.emit_result_message = AsyncMock(side_effect=emit_with_one_transient_failure)

        await agent._receive_messages(
            _client(
                [
                    AssistantMessage(_block(TextBlock, text="background progress")),
                    ResultMessage(
                        "background completion",
                        origin={"kind": "task-notification"},
                    ),
                ]
            ),
            "sess-synthetic-detached-retry",
            "/tmp/work",
            context,
            composite_key=key,
        )

        self.assertEqual(len(attempts), 2)
        self.assertIs(attempts[0], attempts[1])
        self.assertEqual(
            attempts[0].idempotency_key,
            attempts[1].idempotency_key,
        )
        self.assertFalse(agent._has_pending_requests(key))
        self.assertNotIn(key, agent._synthetic_pending_owners)
        self.assertFalse(agent._output_records_for_runtime(key))
        self.assertFalse(service._get_turn_gate(key).lock.locked())

        # The synthetic owner is retired only after the retry succeeds; a
        # subsequent human turn can then acquire the same runtime gate.
        next_context = _context(key, turn_token="next-human")
        next_token = await service.begin_agent_initiated_turn(
            "claude",
            next_context,
            key,
        )
        self.assertTrue(next_token)
        service.release_runtime_turn(next_context)

    async def test_failed_detached_output_does_not_hold_human_turn_after_receiver_error(
        self,
    ):
        key = "session-detached-output-with-human-pending:/tmp/work"
        agent, service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        agent._pending_requests[key] = [request]
        agent.ACTIVITY_OUTPUT_FLUSH_GRACE_SECONDS = 60
        agent._get_formatter = lambda _context: SimpleNamespace(
            format_assistant_message=lambda parts: "\n".join(parts),
            format_toolcall=lambda *_args, **_kwargs: "",
            format_toolcall_label=lambda *_args, **_kwargs: "",
        )
        agent.controller.agent_auth_service = SimpleNamespace(
            maybe_emit_auth_recovery_message=AsyncMock(return_value=False),
        )
        agent.controller.session_handler.handle_session_error = AsyncMock(
            return_value=False,
        )
        allow_retry = asyncio.Event()
        attempts: list[str] = []

        async def emit_result(_context, text, **_kwargs):
            attempts.append(text)
            if not allow_retry.is_set():
                raise RuntimeError("detached delivery unavailable")
            return DeliveryReceipt("message-id")

        agent.emit_result_message = AsyncMock(side_effect=emit_result)

        await agent._receive_messages(
            _failing_client(
                [
                    AssistantMessage(_block(TextBlock, text="detached output")),
                    ResultMessage(
                        "detached result",
                        origin={"kind": "task-notification"},
                    ),
                ],
                RuntimeError("receiver transport failed"),
            ),
            "sess-detached-output-with-human-pending",
            "/tmp/work",
            context,
            composite_key=key,
        )

        self.assertEqual(attempts, ["detached result", "detached result"])
        self.assertFalse(agent._has_pending_requests(key))
        self.assertFalse(service.runtime_turn_active(key))
        retained = agent._output_record(key, None, owner="detached")
        self.assertIsNotNone(retained)
        self.assertEqual(retained.text, "detached result")

        allow_retry.set()
        self.assertFalse(
            await agent._flush_detached_unsolicited_output(key, context)
        )
        self.assertFalse(agent._output_records_for_runtime(key))
        self.assertEqual(
            attempts,
            ["detached result", "detached result", "detached result"],
        )

    async def test_proven_human_background_activity_keeps_run_lineage(self):
        key = "session-positive-background-lineage:/tmp/work"
        agent, service = _build_agent()
        context = _context(key)
        request = _pending_request(key)
        request.context.platform_specific.update(
            {
                "task_trigger_kind": "agent_run",
                "task_execution_id": "human-run",
                "accepted_agent_run_ids": ["human-run"],
                "delivery_key_external": "human-delivery",
            }
        )
        agent._pending_requests[key] = [request]

        class _Formatter:
            @staticmethod
            def format_toolcall(*_args, **_kwargs):
                return "fixture tool"

            @staticmethod
            def format_toolcall_label(*_args, **_kwargs):
                return "fixture tool"

        agent._get_formatter = lambda _context: _Formatter()
        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))
        snapshots = []

        class _Client:
            def receive_messages(self):
                async def stream():
                    yield AssistantMessage(
                        _block(
                            ToolUseBlock,
                            id="human-background-tool",
                            name="Bash",
                            input={
                                "command": "fixture",
                                "run_in_background": True,
                            },
                        )
                    )
                    yield TaskStartedMessage(
                        "human-background-task",
                        tool_use_id="human-background-tool",
                    )
                    yield ResultMessage(
                        "background started",
                        origin={"kind": "human"},
                    )
                    snapshots.extend(
                        service.activities.active_for_runtime("claude", key)
                    )

                return stream()

        await agent._receive_messages(
            _Client(),
            "sess-positive-background-lineage",
            "/tmp/work",
            context,
            composite_key=key,
        )

        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0].run_id, "human-run")
        self.assertEqual(snapshots[0].turn_id, "human-turn")
        self.assertEqual(
            snapshots[0].metadata.get("delivery_key_external"),
            "human-delivery",
        )
        self.assertFalse(snapshots[0].metadata.get("provenance_pending"))


if __name__ == "__main__":
    unittest.main()
