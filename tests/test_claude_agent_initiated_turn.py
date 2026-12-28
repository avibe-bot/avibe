"""Regression: backend output produced WITHOUT an Avibe-initiated turn (a Claude
Code background-task completion or ScheduleWakeup re-invoking the agent loop
inside the same SDK process) must still be delivered to the user.

Before the fix, that output streamed onto ``ClaudeAgent._receive_messages`` after
the previous turn had already released the runtime gate, so the receiver's reused
context carried a stale runtime-turn token and ``_pending_requests`` was empty.
The outbound active-turn guard (``AgentService.emit_matches_runtime_turn``) then
dropped every assistant/tool/result emit as a superseded straggler — the reply
was never persisted, delivered, or pushed (verified in production logs for
session ``ses6efm3vrtnw``).

The fix opens an *agent-initiated* turn when content arrives with no pending
request, so the reply rides the same persist + deliver + notify chokepoints as a
user turn.
"""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from modules.agents.claude_agent import ClaudeAgent
from modules.agents.service import AgentService
from modules.claude_sdk_compat import (
    TextBlock,
    ToolUseBlock,
)
from core.agent_output import DeliveryReceipt
from core.controller import Controller
from core.message_context import resolve_turn_sink_key
from core.message_output import MessageOutput, terminal_output_for
from core.message_dispatcher import (
    ActivityOutputDeliveryError,
    ConsolidatedMessageDispatcher,
)
from core.session_activities import SessionActivityRegistry, TERMINAL_SNAPSHOT_PHASE
from core.run_settlement import SETTLED_BY_TURN_ONLY_RESULT
from core.session_turns import SessionTurnManager
from core.runtime_activation import RuntimeActivationRegistry
from modules.im import MessageContext


# Class names mirror the Claude SDK frames so ``_detect_message_type`` (which maps
# on ``__class__.__name__``) classifies them as assistant / result.
class AssistantMessage:
    """Minimal assistant frame (no text/toolcalls) — just enough to be detected
    as the FIRST content message of an agent-initiated run."""

    error = ""
    content: list = []
    usage = None


class ResultMessage:
    subtype = "success"
    result = "✅ master 回归环境已就绪"
    duration_ms = 1
    duration_api_ms = 1
    session_id = "claude-native-session"
    origin = {"kind": "human"}

    def __init__(self, *, num_turns: int = 1):
        self.num_turns = num_turns


class TaskStartedMessage:
    subtype = "task_started"
    task_id = "task-690"
    description = "Background verification"
    task_type = "local_agent"
    tool_use_id = "tool-690"
    data = {}


class TaskNotificationMessage:
    subtype = "task_notification"
    task_id = "task-690"
    status = "completed"
    output_file = "/tmp/task-690.output"
    summary = "Background verification finished"
    data = {}


def _assistant_then_result_client():
    class _Client:
        def receive_messages(self):
            async def _iterate():
                yield AssistantMessage()
                yield ResultMessage()

            return _iterate()

    return _Client()


def _one_result_client():
    class _Client:
        def receive_messages(self):
            async def _iterate():
                yield ResultMessage()

            return _iterate()

    return _Client()


def _two_result_client():
    class _Client:
        def receive_messages(self):
            async def _iterate():
                yield ResultMessage(num_turns=1)
                yield ResultMessage(num_turns=2)

            return _iterate()

    return _Client()


def _completed_task_then_result_client():
    class _Client:
        def receive_messages(self):
            async def _iterate():
                yield TaskStartedMessage()
                yield TaskNotificationMessage()
                yield ResultMessage()

            return _iterate()

    return _Client()


def _task_notification_then_result_client():
    class _Client:
        def receive_messages(self):
            async def _iterate():
                yield TaskNotificationMessage()
                result = ResultMessage()
                result.origin = {"kind": "task-notification"}
                yield result

            return _iterate()

    return _Client()


def _completed_task_notification_client():
    class _Client:
        def receive_messages(self):
            async def _iterate():
                yield TaskStartedMessage()
                yield TaskNotificationMessage()

            return _iterate()

    return _Client()


def _completed_task_notification_then_wait_client(release: asyncio.Event):
    class _Client:
        def receive_messages(self):
            async def _iterate():
                yield TaskStartedMessage()
                yield TaskNotificationMessage()
                await release.wait()

            return _iterate()

    return _Client()


async def _wait_until(predicate, *, interval: float = 0.01):
    while not predicate():
        await asyncio.sleep(interval)


def _foreground_bash_then_delayed_result_client(
    notification_seen: asyncio.Event,
    release_result: asyncio.Event,
):
    def _content_block(block_type, **values):
        block = object.__new__(block_type)
        for name, value in values.items():
            setattr(block, name, value)
        return block

    class ResultMessage:
        subtype = "success"
        result = "Push branch, confirm repo"
        duration_ms = 1
        origin = {"kind": "human"}

    class _Client:
        def receive_messages(self):
            async def _iterate():
                text_message = AssistantMessage()
                text_message.content = [
                    _content_block(
                        TextBlock,
                        text=(
                            "Two clean commits. Let me run `git push` and "
                            "**confirm** the repo/remote for the PR."
                        ),
                    )
                ]
                yield text_message

                tool_message = AssistantMessage()
                tool_message.content = [
                    _content_block(
                        ToolUseBlock,
                        id="toolu_push",
                        name="Bash",
                        input={
                            "command": "git push",
                            "description": "Push branch, confirm repo",
                        },
                    )
                ]
                yield tool_message

                task_started = TaskStartedMessage()
                task_started.subtype = "task_started"
                task_started.task_id = "task-push"
                task_started.description = "Push branch, confirm repo"
                task_started.tool_use_id = "toolu_push"
                task_started.task_type = "local_bash"
                task_started.data = {}
                yield task_started

                task_completed = TaskNotificationMessage()
                task_completed.subtype = "task_notification"
                task_completed.task_id = "task-push"
                task_completed.status = "completed"
                task_completed.output_file = "/tmp/task-push.output"
                task_completed.summary = "Push branch, confirm repo"
                task_completed.tool_use_id = "toolu_push"
                task_completed.data = {}
                yield task_completed
                yield task_completed
                notification_seen.set()
                await release_result.wait()
                yield ResultMessage()

            return _iterate()

    return _Client()


def _fallback_client(data):
    class ModelRefusalFallbackMessage:
        subtype = "model_refusal_fallback"

        def __init__(self):
            self.data = data

    class _Client:
        def receive_messages(self):
            async def _iterate():
                yield ModelRefusalFallbackMessage()

            return _iterate()

    return _Client()


def _build_agent(*, running_calls=None, mark_idle_calls=None, active_calls=None):
    mark_idle_calls = mark_idle_calls if mark_idle_calls is not None else []
    controller = SimpleNamespace(
        config=SimpleNamespace(platform="slack"),
        im_client=SimpleNamespace(formatter=None),
        settings_manager=SimpleNamespace(sessions=None),
        session_manager=SimpleNamespace(
            get_or_create_session=AsyncMock(return_value=SimpleNamespace(session_active={})),
        ),
        receiver_tasks={},
        claude_sessions={},
        claude_client=SimpleNamespace(_is_skip_message=lambda message: False),
        session_handler=SimpleNamespace(
            mark_session_idle=lambda key: mark_idle_calls.append(key),
            mark_session_active=lambda key: (active_calls.append(key) if active_calls is not None else None),
            touch_session_activity=lambda key: None,
        ),
        note_session_tokens=lambda *a, **k: None,
        emit_agent_message=AsyncMock(return_value=None),
    )
    # INBOUND chokepoint recorder for the agent-initiated turn open.
    controller.session_turns = SimpleNamespace(
        on_running=lambda ctx: (running_calls.append(ctx) if running_calls is not None else None)
    )
    controller._get_session_key = lambda context: "session-key"

    service = AgentService(controller)
    agent = ClaudeAgent(controller)
    service.register(agent)
    controller.agent_service = service

    # Stub the external bits the assistant/result branches touch so the test
    # isolates the agent-initiated-turn contract (mirrors the result-settle test).
    agent._maybe_capture_session_id = lambda *a, **k: None
    agent._consume_suppressed_synthetic_result = lambda *a, **k: False
    agent._handle_auth_failure_result = AsyncMock(return_value=False)
    agent._handle_assistant_terminal_failure = AsyncMock(return_value=False)
    agent._reserved_native_session_id = lambda *a, **k: None
    agent._adopt_pending_turn_token = lambda *a, **k: None
    agent._get_formatter = lambda context: None
    agent._handle_receiver_eof = AsyncMock()
    return agent, service


class _ActivityDeliveryClient:
    def __init__(self, *, fail_delivery: bool = False):
        self.fail_delivery = fail_delivery
        self.sent: list[str] = []
        self.formatter = None

    def should_use_thread_for_reply(self):
        return False

    async def send_message(self, _context, text, parse_mode=None, reply_to=None):
        if self.fail_delivery:
            raise RuntimeError("transport unavailable")
        self.sent.append(text)
        return f"message-{len(self.sent)}"

    async def send_message_with_buttons(
        self,
        context,
        text,
        _keyboard,
        parse_mode=None,
    ):
        return await self.send_message(context, text, parse_mode=parse_mode)


def _install_activity_dispatcher(agent: ClaudeAgent, client: _ActivityDeliveryClient) -> None:
    controller = agent.controller
    controller.config.platform = "discord"
    controller.config.reply_enhancements = False
    controller.config.show_duration = False
    controller.im_client = client
    controller.session_handler.finalize_scheduled_delivery = lambda *_args: None
    controller.get_settings_manager_for_context = lambda _context: SimpleNamespace(
        _canonicalize_message_type=lambda message_type: message_type,
        is_message_type_hidden=lambda *_args: False,
    )
    controller.get_im_client_for_context = lambda _context: client
    controller._get_settings_key = lambda context: context.channel_id
    controller._get_session_key = lambda context: f"{context.platform}::{context.channel_id}"
    controller.mark_turn_complete = lambda _context: None
    controller.emit_agent_message = ConsolidatedMessageDispatcher(
        controller
    ).emit_agent_message


def _dispatcher_owned_emit(service: AgentService, *, message_id="message-id"):
    async def emit(*_args, **kwargs):
        output = kwargs.get("output")
        if isinstance(output, MessageOutput) and output.requires_delivery_for_run_settlement:
            service.activities.settle_completed_output_batch(
                output,
                accepted_message_exists=True,
            )
        return DeliveryReceipt(message_id)

    return AsyncMock(side_effect=emit)


class BeginAgentInitiatedTurnTests(unittest.IsolatedAsyncioTestCase):
    async def test_opens_turn_on_free_gate_so_guard_passes(self):
        running_calls: list = []
        agent, service = _build_agent(running_calls=running_calls)
        context = SimpleNamespace(
            platform_specific={
                "agent_runtime_turn_key": "S:/w",
                "agent_runtime_turn_token": "OLD",
                "agent_session_id": "sess-1",
            }
        )
        # Precondition: the prior turn released the gate, so the stale token on the
        # context fails the guard — exactly the state that dropped the reply.
        self.assertFalse(service.emit_matches_runtime_turn(context))

        token = await service.begin_agent_initiated_turn("claude", context, "S:/w")

        self.assertTrue(token)
        self.assertNotEqual(token, "OLD")
        gate = service._get_turn_gate("S:/w")
        self.assertTrue(gate.lock.locked())
        self.assertEqual(gate.token, token)
        self.assertTrue(gate.runtime_started)
        self.assertEqual(context.platform_specific["agent_runtime_turn_token"], token)
        # The guard now passes — the reply will NOT be dropped.
        self.assertTrue(service.emit_matches_runtime_turn(context))
        # INBOUND chokepoint fired (session → running).
        self.assertEqual(running_calls, [context])

    async def test_noop_when_a_real_turn_holds_the_gate(self):
        agent, service = _build_agent()
        gate = service._get_turn_gate("S:/w")
        await gate.lock.acquire()
        gate.token = "R1"
        gate.backend = "claude"
        context = SimpleNamespace(platform_specific={"agent_session_id": "sess-1"})

        token = await service.begin_agent_initiated_turn("claude", context, "S:/w")

        self.assertIsNone(token)
        # Untouched: the real turn still owns the gate.
        self.assertEqual(gate.token, "R1")

    async def test_does_not_block_when_a_user_turn_is_queued_on_the_gate(self):
        # Regression (Codex P1): an asyncio.Lock can be momentarily unlocked while
        # it still has QUEUED WAITERS (a user turn that blocked on the gate while
        # the previous turn held it). locked() is False then, but awaiting acquire()
        # would suspend the long-lived receiver behind the queued user turn —
        # deadlocking the session (the receiver is what reads that turn's result to
        # release the gate). begin must be strictly non-blocking when a waiter exists.
        agent, service = _build_agent()
        runtime_key = "S:/w"
        gate = service._get_turn_gate(runtime_key)
        await gate.lock.acquire()  # "turn A" holds the gate
        waiter = asyncio.ensure_future(gate.lock.acquire())  # "turn B" queues
        await asyncio.sleep(0)  # let B register as a waiter
        try:
            # The deadlock window: A releases → lock unlocked but B still queued.
            gate.lock.release()
            context = SimpleNamespace(platform_specific={"agent_session_id": "s"})
            token = await asyncio.wait_for(
                service.begin_agent_initiated_turn("claude", context, runtime_key),
                timeout=1.0,  # wait_for proves it returned without suspending behind B
            )
            self.assertIsNone(token)
        finally:
            await waiter  # B acquires
            gate.lock.release()

    async def test_suppressed_synthetic_result_does_not_open_a_turn(self):
        # Regression (Codex P1): a malformed-tool-use synthetic error pops the
        # real pending request and arms _suppressed_synthetic_results for the
        # PAIRED ResultMessage, which is skipped with no terminal emit. Opening an
        # agent-initiated turn for it would leak the gate/pending/active flag and
        # block the next user message. The detection must skip while suppression
        # is pending.
        active_calls: list[str] = []
        agent, service = _build_agent(active_calls=active_calls)
        composite_key = "session-3:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_runtime_turn_token": "OLD",
                "agent_session_id": "sess-3",
            },
        )
        agent._suppressed_synthetic_results.add(composite_key)

        await agent._maybe_begin_agent_initiated_turn(
            context, composite_key, "session-3", "/tmp/work", "session-key"
        )

        gate = service._get_turn_gate(composite_key)
        self.assertFalse(gate.lock.locked())  # no turn opened
        self.assertEqual(gate.token, "")  # no token minted
        self.assertEqual(active_calls, [])  # session not marked active
        self.assertFalse(agent._has_pending_requests(composite_key))  # no synthetic request


class ReceiverOpensAgentInitiatedTurnTests(unittest.IsolatedAsyncioTestCase):
    async def test_stale_receiver_generation_cannot_open_unsolicited_turn(self):
        agent, service = _build_agent()
        registry = RuntimeActivationRegistry()
        old_identity = registry.attach("claude", "session-stale:/tmp/work")
        new_identity = registry.attach("claude", "session-stale:/tmp/work")
        service.activation_registry = registry
        agent.claude_sessions["session-stale:/tmp/work"] = SimpleNamespace(
            _vibe_runtime_activation_identity=new_identity,
        )
        context = SimpleNamespace(
            platform_specific={"agent_session_id": "sess-stale"}
        )

        mode = await agent._maybe_begin_agent_initiated_turn(
            context,
            "session-stale:/tmp/work",
            "session-stale",
            "/tmp/work",
            "session-key",
            message_type="assistant",
            receiver_activation_identity=old_identity,
        )

        gate = service._get_turn_gate("session-stale:/tmp/work")
        self.assertEqual(mode, "detached")
        self.assertFalse(gate.lock.locked())
        self.assertEqual(gate.token, "")

    async def test_stale_receiver_uses_its_frozen_generation_for_activity_frames(self):
        agent, service = _build_agent()
        registry = RuntimeActivationRegistry()
        runtime_key = "session-stale-activity:/tmp/work"
        old_identity = registry.attach("claude", runtime_key)
        current_identity = registry.attach("claude", runtime_key)
        service.activation_registry = registry
        service.activities = SessionActivityRegistry(
            activation_registry=registry,
        )
        self.assertTrue(
            service.activities.set_connection(
                backend="claude",
                runtime_key=runtime_key,
                session_id="sess-stale-activity",
                state="connected",
                activation_identity=current_identity,
            )
        )
        self.assertIsNotNone(
            service.activities.start(
                backend="claude",
                runtime_key=runtime_key,
                session_id="sess-stale-activity",
                activity_id="task-690",
                kind="local_agent",
                activation_identity=current_identity,
            )
        )
        client = _completed_task_notification_client()
        client._vibe_runtime_activation_identity = current_identity
        context = SimpleNamespace(
            platform_specific={"agent_session_id": "sess-stale-activity"}
        )

        await agent._receive_messages(
            client,
            "session-stale-activity",
            "/tmp/work",
            context,
            composite_key=runtime_key,
            receiver_activation_identity=old_identity,
        )

        self.assertTrue(service.activities.has_active("claude", runtime_key))
        self.assertFalse(service.activities.has_completed_output("claude", runtime_key))
        self.assertEqual(
            service.activities.session_state("sess-stale-activity")["connection"],
            "connected",
        )

    async def test_claude_query_waits_until_background_output_is_consumed(self):
        agent, service = _build_agent()
        composite_key = "session-serialized:/tmp/work"
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-serialized",
            activity_id="task-690",
            kind="local_agent",
        )

        waiter = asyncio.create_task(agent._wait_for_activity_output(composite_key))
        await asyncio.sleep(0)
        self.assertFalse(waiter.done())

        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-690",
            status="completed",
            expects_output=True,
        )
        agent._signal_activity_output_settled(composite_key)
        await asyncio.sleep(0)
        self.assertFalse(waiter.done())

        claimed = service.activities.claim_completed_output("claude", composite_key)
        self.assertIsNotNone(claimed)
        self.assertTrue(service.activities.ack_completed_output(claimed))
        await asyncio.wait_for(waiter, timeout=1)

    async def test_separate_same_turn_flushes_keep_distinct_delivery_batches(self):
        agent, service = _build_agent()
        composite_key = "session-multi-activity:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_session_id": "sess-multi-activity",
                "turn_token": "origin-turn",
            },
        )
        pending_request = SimpleNamespace(
            context=SimpleNamespace(
                platform_specific={"turn_token": "origin-turn"},
            ),
            output=None,
            output_activities=[],
        )
        agent._pending_requests[composite_key] = [pending_request]
        agent.emit_result_message = _dispatcher_owned_emit(service)

        def _complete(activity_id: str, summary: str) -> None:
            service.activities.start(
                backend="claude",
                runtime_key=composite_key,
                session_id="sess-multi-activity",
                activity_id=activity_id,
                kind="local_bash",
                turn_id="origin-turn",
            )
            service.activities.complete(
                backend="claude",
                runtime_key=composite_key,
                activity_id=activity_id,
                status="completed",
                metadata={"summary": summary},
                expects_output=True,
            )

        _complete("task-build", "Build finished")
        await agent._maybe_begin_agent_initiated_turn(
            context,
            composite_key,
            "sess-multi-activity",
            "/tmp/work",
            "session-key",
            message_type="assistant",
        )
        self.assertEqual(
            [activity.id for activity in pending_request.output_activities],
            ["task-build"],
        )

        _complete("task-rebuild", "Rebuild finished")
        await agent._maybe_begin_agent_initiated_turn(
            context,
            composite_key,
            "sess-multi-activity",
            "/tmp/work",
            "session-key",
            message_type="result",
        )
        self.assertEqual(
            [activity.id for activity in pending_request.output_activities],
            ["task-build"],
        )

        await agent._receive_messages(
            _one_result_client(),
            "sess-multi-activity",
            "/tmp/work",
            context,
            composite_key=composite_key,
        )

        calls = agent.emit_result_message.await_args_list
        self.assertEqual(len(calls), 2)
        first_output = calls[0].kwargs["output"]
        second_output = calls[1].kwargs["output"]
        self.assertEqual(first_output.activity_ids, ("task-build",))
        self.assertEqual(second_output.activity_ids, ("task-rebuild",))
        self.assertNotEqual(
            first_output.activity_batch_id,
            second_output.activity_batch_id,
        )
        self.assertFalse(service.activities.has_completed_output("claude", composite_key))
        self.assertEqual(pending_request.output_activities, [])
        await asyncio.wait_for(agent._wait_for_activity_output(composite_key), timeout=1)

    async def test_prequeued_same_turn_activities_are_drained_before_result(self):
        agent, service = _build_agent()
        composite_key = "session-prequeued-activities:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_session_id": "sess-prequeued-activities",
                "turn_token": "origin-turn",
            },
        )
        pending_request = SimpleNamespace(
            context=SimpleNamespace(
                platform_specific={"turn_token": "origin-turn"},
            ),
            output=None,
            output_activities=[],
        )
        agent._pending_requests[composite_key] = [pending_request]
        agent.emit_result_message = _dispatcher_owned_emit(service)

        for activity_id in ("task-build", "task-rebuild"):
            service.activities.start(
                backend="claude",
                runtime_key=composite_key,
                session_id="sess-prequeued-activities",
                activity_id=activity_id,
                kind="local_bash",
                turn_id="origin-turn",
            )
            service.activities.complete(
                backend="claude",
                runtime_key=composite_key,
                activity_id=activity_id,
                status="completed",
                metadata={"summary": f"{activity_id} finished"},
                expects_output=True,
            )

        await agent._receive_messages(
            _one_result_client(),
            "sess-prequeued-activities",
            "/tmp/work",
            context,
            composite_key=composite_key,
        )

        output = agent.emit_result_message.await_args.kwargs["output"]
        self.assertEqual(output.activity_id, "task-rebuild")
        self.assertFalse(service.activities.has_completed_output("claude", composite_key))
        self.assertEqual(pending_request.output_activities, [])
        await asyncio.wait_for(agent._wait_for_activity_output(composite_key), timeout=1)

    async def test_agent_initiated_turn_retains_prequeued_activity_batch(self):
        agent, service = _build_agent()
        composite_key = "session-synthetic-batch:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_runtime_turn_token": "OLD-TURN",
                "turn_token": "origin-turn",
                "agent_session_id": "sess-synthetic-batch",
            },
        )
        for activity_id in ("task-build", "task-rebuild"):
            service.activities.start(
                backend="claude",
                runtime_key=composite_key,
                session_id="sess-synthetic-batch",
                activity_id=activity_id,
                kind="local_bash",
                turn_id="origin-turn",
            )
            service.activities.complete(
                backend="claude",
                runtime_key=composite_key,
                activity_id=activity_id,
                status="completed",
                metadata={"summary": f"{activity_id} finished"},
                expects_output=True,
            )

        mode = await agent._maybe_begin_agent_initiated_turn(
            context,
            composite_key,
            "sess-synthetic-batch",
            "/tmp/work",
            "session-key",
            message_type="assistant",
        )

        self.assertIsNone(mode)
        pending_request = agent._pending_requests[composite_key][0]
        self.assertEqual(
            [activity.id for activity in pending_request.output_activities],
            ["task-build", "task-rebuild"],
        )
        gate = service._get_turn_gate(composite_key)
        self.assertTrue(gate.lock.locked())

        synthetic_turn = context.platform_specific["turn_token"]
        self.assertNotEqual(synthetic_turn, "origin-turn")
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-synthetic-batch",
            activity_id="task-followup",
            kind="local_bash",
            turn_id=synthetic_turn,
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-followup",
            status="completed",
            metadata={"summary": "task-followup finished"},
            expects_output=True,
        )

        async def _emit_result(ctx, *_args, **kwargs):
            service.activities.settle_completed_output_batch(
                kwargs["output"],
                accepted_message_exists=True,
            )
            service.release_runtime_turn(ctx)
            return DeliveryReceipt("message-id")

        agent.emit_result_message = AsyncMock(side_effect=_emit_result)
        await agent._receive_messages(
            _one_result_client(),
            "sess-synthetic-batch",
            "/tmp/work",
            context,
            composite_key=composite_key,
        )

        output = agent.emit_result_message.await_args.kwargs["output"]
        self.assertEqual(output.activity_id, "task-followup")
        self.assertFalse(agent._has_pending_requests(composite_key))
        self.assertFalse(service.activities.has_completed_output("claude", composite_key))
        self.assertFalse(gate.lock.locked())

    async def test_empty_synthetic_owner_does_not_claim_later_activity(self):
        agent, service = _build_agent()
        composite_key = "session-synthetic-empty-owner:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_session_id": "sess-synthetic-empty-owner",
            },
        )

        mode = await agent._maybe_begin_agent_initiated_turn(
            context,
            composite_key,
            "sess-synthetic-empty-owner",
            "/tmp/work",
            "session-key",
            message_type="assistant",
        )
        self.assertIsNone(mode)
        synthetic = agent._synthetic_pending_owners[composite_key]
        self.assertEqual(synthetic.output_activities, [])

        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-synthetic-empty-owner",
            activity_id="task-later",
            kind="local_bash",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-later",
            status="completed",
            metadata={"summary": "Later task finished"},
            expects_output=True,
        )
        agent.emit_result_message = AsyncMock()

        retry = await agent._flush_completed_activity_outputs(
            composite_key,
            context,
        )

        self.assertTrue(retry)
        self.assertEqual(synthetic.output_activities, [])
        self.assertTrue(
            service.activities.has_completed_output("claude", composite_key)
        )
        self.assertFalse(agent.emit_result_message.await_count)

        await agent._retire_synthetic_pending_owner(composite_key, context, owner=synthetic)
        self.assertFalse(agent._has_pending_requests(composite_key))
        self.assertFalse(service._get_turn_gate(composite_key).lock.locked())

    async def test_interrupted_synthetic_turn_settle_still_releases_its_waiter(self):
        # Retirement runs after the output record is gone, so nothing retries an
        # interrupted settle; the waiter must be released on failure and on
        # cancellation alike, cancellation must still propagate, and an error
        # outcome must still reach the Turn instead of settling as completed.
        for error, propagates, is_error in (
            (RuntimeError("dispatcher unavailable"), False, False),
            (asyncio.CancelledError(), True, False),
            (RuntimeError("settings unavailable"), False, True),
        ):
            with self.subTest(error=type(error).__name__, is_error=is_error):
                agent, service = _build_agent()
                composite_key = "session-synthetic-settle-interrupted:/tmp/work"
                context = SimpleNamespace(
                    user_id="U1",
                    channel_id="C1",
                    platform="avibe",
                    platform_specific={
                        "agent_runtime_turn_key": composite_key,
                        "agent_session_id": "sess-synthetic-settle-interrupted",
                    },
                )
                await agent._maybe_begin_agent_initiated_turn(
                    context,
                    composite_key,
                    "sess-synthetic-settle-interrupted",
                    "/tmp/work",
                    "session-key",
                    message_type="assistant",
                )
                synthetic = agent._synthetic_pending_owners[composite_key]
                settled: list[str] = []
                latched: list[tuple[bool, str]] = []
                agent.controller.emit_agent_message = AsyncMock(side_effect=error)
                agent.controller.mark_turn_complete = (
                    lambda _ctx, *, settled_by: settled.append(settled_by)
                )
                agent.controller.session_turns.on_terminal_result = (
                    lambda _ctx, *, is_error, settled_by: latched.append((is_error, settled_by))
                )

                if propagates:
                    with self.assertRaises(type(error)):
                        await agent._retire_synthetic_pending_owner(
                            composite_key, context, owner=synthetic, is_error=is_error,
                        )
                else:
                    self.assertTrue(
                        await agent._retire_synthetic_pending_owner(
                            composite_key, context, owner=synthetic, is_error=is_error,
                        )
                    )

                self.assertEqual(settled, [SETTLED_BY_TURN_ONLY_RESULT])
                if is_error:
                    self.assertEqual(latched, [(True, SETTLED_BY_TURN_ONLY_RESULT)])
                self.assertFalse(agent._has_pending_requests(composite_key))
                self.assertFalse(service.runtime_turn_active(composite_key))

    async def test_output_during_synthetic_turn_settle_opens_the_next_turn(self):
        # The settling Turn still holds the gate. Output classified against it
        # would be a detached record that the release then delivers outside any
        # Turn, concurrently with whatever Turn is admitted next.
        agent, service = _build_agent()
        composite_key = "session-synthetic-settle-window:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_session_id": "sess-synthetic-settle-window",
            },
        )
        begin_args = (
            context,
            composite_key,
            "sess-synthetic-settle-window",
            "/tmp/work",
            "session-key",
        )
        await agent._maybe_begin_agent_initiated_turn(*begin_args, message_type="assistant")
        settling_owner = agent._synthetic_pending_owners[composite_key]
        settle_entered = asyncio.Event()
        finish_settle = asyncio.Event()

        async def slow_settle(*_args, **_kwargs):
            settle_entered.set()
            await finish_settle.wait()

        agent.controller.emit_agent_message = AsyncMock(side_effect=slow_settle)
        retirement = asyncio.create_task(
            agent._retire_synthetic_pending_owner(
                composite_key, context, owner=settling_owner,
            )
        )
        await asyncio.wait_for(settle_entered.wait(), timeout=1)
        next_output = asyncio.create_task(
            agent._maybe_begin_agent_initiated_turn(*begin_args, message_type="assistant")
        )
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertFalse(next_output.done())

        finish_settle.set()
        self.assertTrue(await asyncio.wait_for(retirement, timeout=1))
        self.assertIsNone(await asyncio.wait_for(next_output, timeout=1))

        next_owner = agent._synthetic_pending_owners[composite_key]
        self.assertIsNot(next_owner, settling_owner)
        self.assertEqual(agent._output_records_for_runtime(composite_key), [])
        self.assertTrue(service.runtime_turn_active(composite_key))

    async def test_the_empty_end_of_its_own_turn_says_that_there_were_words(self):
        """They go out by themselves before it. Where nobody is shown them, their Session has to be asked (``ask_again``)."""
        for text, words in (("The tests are through.", {"last_words": ["run_1"], "origin_turn": "turn_1"}), ("", {"origin_turn": "turn_1"})):
            with self.subTest(text=text):
                agent, service = _build_agent()
                composite_key = "session-own-turn:/tmp/work"
                context = SimpleNamespace(user_id="U1", channel_id="C1", platform="avibe", platform_specific={
                    "agent_runtime_turn_key": composite_key, "agent_session_id": "sess-own-turn"})
                service.activities.start(backend="claude", runtime_key=composite_key, session_id="sess-own-turn",
                                         activity_id="tests", kind="local_agent", run_id="run_1", turn_id="turn_1")
                service.activities.complete(backend="claude", runtime_key=composite_key, activity_id="tests",
                                            status="completed", metadata={}, expects_output=True)
                ended = asyncio.Event()

                class _Client:
                    def receive_messages(self):
                        async def _iterate():
                            result = ResultMessage()
                            result.origin, result.result = {"kind": "task-notification"}, text
                            yield result
                            await asyncio.wait_for(ended.wait(), timeout=2)

                        return _iterate()

                agent.emit_result_message = AsyncMock(side_effect=_dispatcher_owned_emit(service))
                ends = []

                async def emit(_context, _kind, said, *_args, output=None, **_kwargs):
                    if output is not None and output.completes_turn:
                        ends.append((said, dict(output.metadata)))
                        ended.set()

                agent.controller.emit_agent_message = AsyncMock(side_effect=emit)
                await agent._receive_messages(_Client(), "sess-own-turn", "/tmp/work", context, composite_key=composite_key)
                self.assertEqual(ends, [("", words)])

    async def test_synthetic_owner_transfers_claimed_activity_batch_to_detached_result(self):
        agent, service = _build_agent()
        composite_key = "session-synthetic-claimed-batch:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_session_id": "sess-synthetic-claimed-batch",
            },
        )
        for activity_id, summary in (
            ("task-one", "First task finished"),
        ):
            service.activities.start(
                backend="claude",
                runtime_key=composite_key,
                session_id="sess-synthetic-claimed-batch",
                activity_id=activity_id,
                kind="local_agent",
            )
            service.activities.complete(
                backend="claude",
                runtime_key=composite_key,
                activity_id=activity_id,
                status="completed",
                metadata={"summary": summary},
                expects_output=True,
            )

        fallback_seen = asyncio.Event()
        release_result = asyncio.Event()
        release_receiver = asyncio.Event()

        class ModelRefusalFallbackMessage:
            subtype = "model_refusal_fallback"
            data = {
                "originalModel": "claude-fable-5",
                "fallbackModel": "claude-opus-4-8",
                "content": "Provider fallback",
            }

        class _Client:
            def receive_messages(self):
                async def _iterate():
                    yield ModelRefusalFallbackMessage()
                    fallback_seen.set()
                    await release_result.wait()
                    result = ResultMessage()
                    result.origin = {"kind": "task-notification"}
                    yield result
                    await release_receiver.wait()

                return _iterate()

        result_emitted = asyncio.Event()
        dispatcher_emit = _dispatcher_owned_emit(service)

        async def emit_result(*args, **kwargs):
            result_emitted.set()
            return await dispatcher_emit(*args, **kwargs)

        agent.emit_result_message = AsyncMock(side_effect=emit_result)
        receiver = asyncio.create_task(
            agent._receive_messages(
                _Client(),
                "sess-synthetic-claimed-batch",
                "/tmp/work",
                context,
                composite_key=composite_key,
            )
        )
        await asyncio.wait_for(fallback_seen.wait(), timeout=1)
        synthetic = agent._synthetic_pending_owners[composite_key]
        self.assertEqual(
            [activity.id for activity in synthetic.output_activities],
            ["task-one"],
        )

        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-synthetic-claimed-batch",
            activity_id="task-two",
            kind="local_agent",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-two",
            status="completed",
            metadata={"summary": "Second task finished"},
            expects_output=True,
        )

        release_result.set()
        await asyncio.wait_for(result_emitted.wait(), timeout=1)
        self.assertEqual(
            agent.emit_result_message.await_args.kwargs["output"].activity_ids,
            ("task-one",),
        )
        next_activity = service.activities.claim_completed_output(
            "claude",
            composite_key,
        )
        self.assertIsNotNone(next_activity)
        self.assertEqual(next_activity.id, "task-two")
        service.activities.requeue_completed_output(next_activity)

        release_receiver.set()
        await asyncio.wait_for(receiver, timeout=1)

    async def test_synthetic_activity_delivery_retries_while_receiver_stays_open(self):
        agent, service = _build_agent()
        agent.ACTIVITY_OUTPUT_FLUSH_GRACE_SECONDS = 0
        composite_key = "session-synthetic-activity-retry:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_session_id": "sess-synthetic-activity-retry",
            },
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-synthetic-activity-retry",
            activity_id="task-one",
            kind="local_agent",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-one",
            status="completed",
            metadata={"summary": "First task finished"},
            expects_output=True,
        )

        fallback_seen = asyncio.Event()
        result_seen = asyncio.Event()
        retry_succeeded = asyncio.Event()
        release_receiver = asyncio.Event()
        output_attempts = []

        class ModelRefusalFallbackMessage:
            subtype = "model_refusal_fallback"
            data = {
                "originalModel": "claude-fable-5",
                "fallbackModel": "claude-opus-4-8",
                "content": "Provider fallback",
            }

        agent.controller.emit_agent_message = AsyncMock(return_value="message-id")

        async def emit_result(_context, _text, **kwargs):
            output = kwargs["output"]
            output_attempts.append(output)
            if len(output_attempts) == 1:
                raise RuntimeError("temporary Activity delivery failure")
            self.assertTrue(
                service.activities.settle_completed_output_batch(
                    output,
                    accepted_message_exists=True,
                )
            )
            retry_succeeded.set()
            return DeliveryReceipt("message-id")

        agent.emit_result_message = AsyncMock(side_effect=emit_result)

        class _Client:
            def receive_messages(self):
                async def _iterate():
                    yield ModelRefusalFallbackMessage()
                    fallback_seen.set()
                    result = ResultMessage()
                    result.origin = {"kind": "task-notification"}
                    yield result
                    result_seen.set()
                    await release_receiver.wait()

                return _iterate()

        receiver = asyncio.create_task(
            agent._receive_messages(
                _Client(),
                "sess-synthetic-activity-retry",
                "/tmp/work",
                context,
                composite_key=composite_key,
            )
        )
        await asyncio.wait_for(fallback_seen.wait(), timeout=1)
        await asyncio.wait_for(result_seen.wait(), timeout=1)
        await asyncio.wait_for(retry_succeeded.wait(), timeout=1)
        await asyncio.wait_for(
            _wait_until(
                lambda: composite_key not in agent._synthetic_pending_owners,
            ),
            timeout=1,
        )

        self.assertEqual(len(output_attempts), 2)
        self.assertEqual(
            output_attempts[0].idempotency_key,
            output_attempts[1].idempotency_key,
        )
        self.assertEqual(output_attempts[0].activity_ids, ("task-one",))
        self.assertNotIn(composite_key, agent._synthetic_pending_owners)
        self.assertFalse(agent._has_pending_requests(composite_key))
        self.assertFalse(service.activities.has_completed_output("claude", composite_key))
        self.assertFalse(service.activities.has_claimed_output("claude", composite_key))
        self.assertFalse(service._get_turn_gate(composite_key).lock.locked())

        release_receiver.set()
        await asyncio.wait_for(receiver, timeout=1)

    async def test_retained_detached_text_is_not_overwritten_by_later_assistant_phase(
        self,
    ):
        agent, _service = _build_agent()
        composite_key = "session-retained-detached-phase:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_session_id": "sess-retained-detached-phase",
            },
        )
        retained = agent._detached_phase(composite_key)
        agent._classify_output_record(retained, context, text="retained payload")
        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))
        assistant_seen = asyncio.Event()
        release_result = asyncio.Event()

        class _Client:
            def receive_messages(self):
                async def _iterate():
                    assistant = AssistantMessage()
                    assistant.content = [TextBlock(text="later phase")]
                    yield assistant
                    assistant_seen.set()
                    await release_result.wait()
                    result = ResultMessage()
                    result.origin = {"kind": "task-notification"}
                    yield result

                return _iterate()

        receiver = asyncio.create_task(
            agent._receive_messages(
                _Client(),
                "sess-retained-detached-phase",
                "/tmp/work",
                context,
                composite_key=composite_key,
            )
        )
        await asyncio.wait_for(assistant_seen.wait(), timeout=1)
        self.assertEqual(
            retained.text,
            "retained payload",
        )
        self.assertEqual(
            agent._extract_text_blocks(
                agent._buffered_assistant_messages[composite_key][0][0], context,
            ),
            "later phase",
        )
        self.assertEqual(
            len(agent._buffered_assistant_messages[composite_key]),
            1,
        )
        release_result.set()
        await asyncio.wait_for(receiver, timeout=1)

        self.assertEqual(agent.emit_result_message.await_count, 2)
        self.assertEqual(
            agent.emit_result_message.await_args_list[0].args[1],
            "retained payload",
        )
        self.assertEqual(
            agent.emit_result_message.await_args_list[1].args[1],
            "later phase",
        )
        first_output = agent.emit_result_message.await_args_list[0].kwargs["output"]
        later_output = agent.emit_result_message.await_args_list[1].kwargs["output"]
        self.assertNotEqual(
            first_output.idempotency_key,
            later_output.idempotency_key,
        )
        self.assertNotEqual(
            first_output.metadata["provenance_phase_id"],
            later_output.metadata["provenance_phase_id"],
        )
        self.assertFalse(agent._output_records_for_runtime(composite_key))

    async def test_later_failure_result_cannot_rewrite_delivery_pending_payload(self):
        agent, service = _build_agent()
        key = "session-late-failure:/tmp/work"
        context = SimpleNamespace(
            user_id="U1", channel_id="C1", platform="avibe",
            platform_specific={"agent_runtime_turn_key": key},
        )
        agent.ACTIVITY_OUTPUT_FLUSH_GRACE_SECONDS = 0.01
        agent._get_formatter = lambda _ctx: SimpleNamespace(
            format_assistant_message=lambda parts: "\n".join(parts),
        )
        terminal_seen = asyncio.Event()
        release = asyncio.Event()
        accept = asyncio.Event()
        attempts = []

        async def emit(_context, text, **kwargs):
            attempts.append((text, kwargs["output"]))
            if not accept.is_set():
                raise RuntimeError("transport temporarily unavailable")
            return DeliveryReceipt("accepted")

        agent.emit_result_message = AsyncMock(side_effect=emit)

        class Client:
            def receive_messages(self):
                async def frames():
                    assistant = AssistantMessage()
                    assistant.content = [TextBlock(text="original selected payload")]
                    yield assistant
                    result = ResultMessage()
                    result.origin = {"kind": "task-notification"}
                    result.result = "original selected payload"
                    yield result
                    later = ResultMessage(num_turns=2)
                    later.origin = {"kind": "task-notification"}
                    later.subtype = "error_during_execution"
                    later.result = "later failure"
                    yield later
                    terminal_seen.set()
                    await release.wait()
                return frames()

        receiver = asyncio.create_task(agent._receive_messages(
            Client(), "late-failure", "/tmp/work", context, composite_key=key,
        ))
        try:
            await asyncio.wait_for(terminal_seen.wait(), timeout=1)
            original_id = attempts[0][1].idempotency_key
            self.assertTrue(all(
                text == "original selected payload"
                for text, output in attempts if output.idempotency_key == original_id
            ))
            accept.set()
            await asyncio.wait_for(_wait_until(
                lambda: not agent._has_pending_requests(key)
            ), timeout=1)
            identities = {output.idempotency_key for _, output in attempts}
            self.assertEqual(len(identities), 2)
            self.assertTrue(all(
                text == "original selected payload"
                for text, output in attempts if output.idempotency_key == original_id
            ))
            self.assertFalse(service.runtime_turn_active(key))
        finally:
            release.set()
            await asyncio.wait_for(receiver, timeout=1)

    async def test_eof_retires_dead_client_while_detached_recovery_owner_survives(self):
        agent, service = _build_agent()
        composite_key = "session-dead-client-recovery:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_session_id": "sess-dead-client-recovery",
            },
        )
        agent.emit_result_message = AsyncMock(
            side_effect=RuntimeError("delivery unavailable"),
        )
        receiver_started = asyncio.Event()

        class _Client:
            def receive_messages(self):
                async def _iterate():
                    assistant = AssistantMessage()
                    assistant.content = [TextBlock(text="detached payload")]
                    yield assistant
                    receiver_started.set()
                    result = ResultMessage()
                    result.origin = {"kind": "task-notification"}
                    yield result

                return _iterate()

        client = _Client()
        receiver = asyncio.create_task(
            agent._receive_messages(
                client,
                "sess-dead-client-recovery",
                "/tmp/work",
                context,
                composite_key=composite_key,
            )
        )
        agent.claude_sessions[composite_key] = client
        agent.receiver_tasks[composite_key] = receiver
        await asyncio.wait_for(receiver_started.wait(), timeout=1)
        await asyncio.wait_for(receiver, timeout=1)

        self.assertNotIn(composite_key, agent.claude_sessions)
        self.assertNotIn(composite_key, agent.receiver_tasks)
        self.assertTrue(agent._has_synthetic_delivery_pending(composite_key))
        self.assertTrue(service.runtime_turn_active(composite_key))

        recovery_task = agent._activity_flush_tasks.pop(composite_key, None)
        if recovery_task is not None:
            recovery_task.cancel()
            await asyncio.gather(recovery_task, return_exceptions=True)

    async def test_pending_activity_batch_scans_past_older_queue_head(self):
        agent, service = _build_agent()
        composite_key = "session-interleaved-batch:/tmp/work"
        context = SimpleNamespace(
            platform_specific={
                "agent_session_id": "sess-interleaved-batch",
                "turn_token": "current-turn",
            },
        )
        pending_request = SimpleNamespace(
            context=SimpleNamespace(
                platform_specific={"turn_token": "current-turn"},
            ),
            output_activities=[],
        )
        agent._pending_requests[composite_key] = [pending_request]

        for activity_id, turn_id in (
            ("task-detached", "older-turn"),
            ("task-current-a", "current-turn"),
            ("task-current-b", "current-turn"),
        ):
            service.activities.start(
                backend="claude",
                runtime_key=composite_key,
                session_id="sess-interleaved-batch",
                activity_id=activity_id,
                kind="local_bash",
                turn_id=turn_id,
            )
            service.activities.complete(
                backend="claude",
                runtime_key=composite_key,
                activity_id=activity_id,
                status="completed",
                expects_output=True,
            )

        await agent._maybe_begin_agent_initiated_turn(
            context,
            composite_key,
            "sess-interleaved-batch",
            "/tmp/work",
            "session-key",
            message_type="result",
        )

        self.assertEqual(
            [activity.id for activity in pending_request.output_activities],
            ["task-current-a", "task-current-b"],
        )
        self.assertTrue(
            service.activities.settle_completed_output_batch(
                pending_request.output,
                accepted_message_exists=True,
            )
        )
        agent._clear_request_activities(pending_request)
        detached = service.activities.claim_completed_output("claude", composite_key)
        self.assertIsNotNone(detached)
        self.assertEqual(detached.id, "task-detached")
        service.activities.ack_completed_output(detached)

    async def test_terminal_only_task_event_stays_provenance_pending(self):
        agent, service = _build_agent()
        composite_key = "session-terminal-only:/tmp/work"
        pending_context = SimpleNamespace(
            platform_specific={"turn_token": "current-turn"},
        )
        agent._pending_requests[composite_key] = [SimpleNamespace(context=pending_context)]
        context = SimpleNamespace(
            platform_specific={"agent_session_id": "sess-terminal-only"},
        )

        self.assertTrue(
            agent._handle_activity_message(
                TaskNotificationMessage(),
                composite_key,
                context,
            )
        )

        activity = service.activities.claim_completed_output("claude", composite_key)
        self.assertIsNotNone(activity)
        self.assertIsNone(activity.turn_id)
        self.assertTrue(activity.metadata["provenance_pending"])

    async def test_failed_activity_snapshot_waits_for_run_owner_ack(self):
        agent, service = _build_agent()
        composite_key = "session-failed-activity:/tmp/work"
        context = SimpleNamespace(
            platform_specific={"agent_session_id": "sess-failed-activity"},
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-failed-activity",
            activity_id="task-failed",
            kind="local_agent",
            run_id="run-failed",
        )
        agent.controller.scheduled_task_service = SimpleNamespace(
            settle_activity_runs=Mock(side_effect=RuntimeError("store unavailable")),
        )
        original_complete = service.activities.complete
        service.activities.complete = Mock(wraps=original_complete)
        original_ack = service.activities.ack_recovered_terminal
        service.activities.ack_recovered_terminal = Mock(wraps=original_ack)
        failed = SimpleNamespace(
            subtype="task_notification",
            task_id="task-failed",
            status="failed",
            summary="Background verification failed",
            data={},
        )

        self.assertTrue(
            agent._handle_activity_message(
                failed,
                composite_key,
                context,
            )
        )

        call = service.activities.complete.call_args
        self.assertTrue(call.kwargs["retain_terminal_snapshot"])
        completed = agent.controller.scheduled_task_service.settle_activity_runs.call_args.args[0]
        self.assertEqual(completed.status, "failed")
        service.activities.ack_recovered_terminal.assert_not_called()

    async def test_ambiguous_activity_does_not_copy_pending_delivery_target(self):
        agent, service = _build_agent()
        composite_key = "session-delivery-origin:/tmp/work"
        origin_context = SimpleNamespace(
            platform_specific={
                "turn_token": "origin-turn",
                "delivery_key_external": "slack::channel::C-ORIGIN",
            },
        )
        agent._pending_requests[composite_key] = [SimpleNamespace(context=origin_context)]
        receiver_context = SimpleNamespace(
            platform_specific={"agent_session_id": "sess-delivery-origin"},
        )

        self.assertTrue(
            agent._handle_activity_message(
                TaskStartedMessage(),
                composite_key,
                receiver_context,
            )
        )
        agent._pending_requests[composite_key] = [
            SimpleNamespace(
                context=SimpleNamespace(
                    platform_specific={
                        "turn_token": "newer-turn",
                        "delivery_key_external": "slack::channel::C-NEWER",
                    },
                )
            )
        ]

        self.assertTrue(
            agent._handle_activity_message(
                TaskNotificationMessage(),
                composite_key,
                receiver_context,
            )
        )

        activity = service.activities.claim_completed_output("claude", composite_key)
        self.assertIsNotNone(activity)
        self.assertNotIn("delivery_key_external", activity.metadata)
        self.assertIsNone(activity.turn_id)

    async def test_completed_task_notification_at_eof_settles_without_sdk_summary(self):
        agent, service = _build_agent()
        composite_key = "session-eof:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_runtime_turn_token": "old-turn",
                "turn_token": "origin-turn",
                "agent_session_id": "sess-eof",
            },
        )
        agent.emit_result_message = AsyncMock()
        agent.controller.emit_agent_message = _dispatcher_owned_emit(service)

        await agent._receive_messages(
            _completed_task_notification_client(),
            "session-eof",
            "/tmp/work",
            context,
            composite_key=composite_key,
        )

        # The SDK summary is a CLI receipt, not assistant output: it stays
        # invisible and the Activity settles through the silent result path.
        agent.emit_result_message.assert_not_awaited()
        silent_calls = [
            call
            for call in agent.controller.emit_agent_message.await_args_list
            if call.args[1:3] == ("result", "")
        ]
        self.assertEqual(len(silent_calls), 1)
        output = silent_calls[0].kwargs["output"]
        self.assertTrue(output.detached)
        self.assertFalse(output.completes_turn)
        self.assertTrue(output.completes_run)
        self.assertIsNone(service.activities.claim_completed_output("claude", composite_key))

    async def test_completed_task_notification_flushes_while_receiver_stays_open(self):
        agent, service = _build_agent()
        agent.ACTIVITY_OUTPUT_FLUSH_GRACE_SECONDS = 0
        composite_key = "session-live-flush:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_runtime_turn_token": "old-turn",
                "turn_token": "origin-turn",
                "agent_session_id": "sess-live-flush",
            },
        )
        emitted = asyncio.Event()
        dispatcher_emit = _dispatcher_owned_emit(service)

        async def _emit(*args, **kwargs):
            if args[1:3] == ("result", ""):
                emitted.set()
            return await dispatcher_emit(*args, **kwargs)

        agent.emit_result_message = AsyncMock()
        agent.controller.emit_agent_message = AsyncMock(side_effect=_emit)
        release = asyncio.Event()
        receiver = asyncio.create_task(
            agent._receive_messages(
                _completed_task_notification_then_wait_client(release),
                "session-live-flush",
                "/tmp/work",
                context,
                composite_key=composite_key,
            )
        )
        try:
            await asyncio.wait_for(emitted.wait(), timeout=1)
            self.assertFalse(receiver.done())
            agent.emit_result_message.assert_not_awaited()
            output = next(
                call.kwargs["output"]
                for call in agent.controller.emit_agent_message.await_args_list
                if call.args[1:3] == ("result", "")
            )
            self.assertTrue(output.detached)
            self.assertFalse(output.completes_turn)
            self.assertTrue(output.completes_run)
            self.assertIsNone(
                service.activities.claim_completed_output("claude", composite_key)
            )
        finally:
            release.set()
            await receiver

    async def test_foreground_tool_activity_waits_for_result_and_uses_assistant_text(self):
        agent, service = _build_agent()
        agent._adopt_pending_turn_token = ClaudeAgent._adopt_pending_turn_token
        agent.ACTIVITY_OUTPUT_FLUSH_GRACE_SECONDS = 0
        formatter = SimpleNamespace(
            escape_special_chars=lambda text: text.replace("`", "\\`").replace(
                "*", "\\*"
            ),
            format_assistant_message=lambda parts: "\n\n".join(parts),
            format_toolcall=lambda *_args, **_kwargs: "Bash tool call",
            format_toolcall_label=lambda *_args, **_kwargs: "Push branch, confirm repo",
        )
        agent._get_formatter = lambda _context: formatter
        emitted_provenance = []

        async def _emit_result(context, _text, *, request=None, output=None, **_kwargs):
            semantics = output or terminal_output_for(request)
            emitted_provenance.append(semantics.provenance(context))
            return DeliveryReceipt("message-id")

        agent.emit_result_message = AsyncMock(side_effect=_emit_result)
        composite_key = "session-foreground-bash:/tmp/work"
        origin_context = SimpleNamespace(
            platform_specific={
                "task_trigger_kind": "agent_run",
                "task_execution_id": "run-origin",
                "turn_token": "turn-origin",
            }
        )
        queued_context = SimpleNamespace(
            platform_specific={
                "task_trigger_kind": "agent_run",
                "task_execution_id": "run-followup",
                "turn_token": "turn-followup",
            }
        )
        origin_request = SimpleNamespace(context=origin_context)
        queued_request = SimpleNamespace(context=queued_context)
        agent._pending_requests[composite_key] = [origin_request, queued_request]
        receiver_context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={"agent_session_id": "sess-foreground-bash"},
        )
        notification_seen = asyncio.Event()
        release_result = asyncio.Event()
        receiver = asyncio.create_task(
            agent._receive_messages(
                _foreground_bash_then_delayed_result_client(
                    notification_seen,
                    release_result,
                ),
                "session-foreground-bash",
                "/tmp/work",
                receiver_context,
                composite_key=composite_key,
            )
        )

        await asyncio.wait_for(notification_seen.wait(), timeout=1)
        await asyncio.sleep(0.01)

        agent.emit_result_message.assert_not_awaited()
        self.assertEqual(
            agent._pending_requests[composite_key],
            [origin_request, queued_request],
        )
        self.assertFalse(
            service.activities.has_completed_output("claude", composite_key)
        )

        release_result.set()
        await asyncio.wait_for(receiver, timeout=1)

        agent.emit_result_message.assert_awaited_once()
        self.assertEqual(
            agent.emit_result_message.await_args.args[1],
            (
                "Two clean commits. Let me run `git push` and **confirm** the "
                "repo/remote for the PR."
            ),
        )
        self.assertEqual(agent._pending_requests[composite_key], [queued_request])
        self.assertEqual(emitted_provenance[0]["run_id"], "run-origin")

    async def test_terminal_result_survives_receipt_binding_persistence_failure(self):
        class _ToggleStore:
            def __init__(self):
                self.fail = False
                self.records = {}

            def list_connections(self):
                return []

            def list_activities(self):
                return []

            def upsert_activity(self, payload, *, phase):
                if self.fail:
                    raise RuntimeError("activity store unavailable")
                self.records[payload["id"]] = (dict(payload), phase)

        agent, service = _build_agent()
        store = _ToggleStore()
        service.activities = SessionActivityRegistry(store)
        agent.ACTIVITY_OUTPUT_FLUSH_GRACE_SECONDS = 0
        agent._get_formatter = lambda _context: SimpleNamespace(
            format_toolcall=lambda *_args, **_kwargs: "fixture tool",
            format_toolcall_label=lambda *_args, **_kwargs: "fixture tool",
        )
        composite_key = "session-provenance-store-failure:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_session_id": "sess-provenance-store-failure",
                "turn_token": "human-turn",
            },
        )
        request = SimpleNamespace(
            context=SimpleNamespace(
                platform_specific={
                    "turn_token": "human-turn",
                    "task_trigger_kind": "agent_run",
                    "task_execution_id": "human-run",
                }
            )
        )
        agent._pending_requests[composite_key] = [request]
        emitted = []
        result_processed = asyncio.Event()
        release_receiver = asyncio.Event()

        async def emit_result(_context, text, **kwargs):
            emitted.append((text, kwargs))
            output = kwargs.get("output")
            if isinstance(output, MessageOutput):
                service.activities.settle_completed_output_batch(
                    output,
                    accepted_message_exists=True,
                )
            return DeliveryReceipt("message-id")

        agent.emit_result_message = AsyncMock(side_effect=emit_result)

        async def emit_agent_message(_context, _kind, _text, **kwargs):
            output = kwargs.get("output")
            if isinstance(output, MessageOutput):
                service.activities.settle_completed_output_batch(
                    output,
                    accepted_message_exists=True,
                )
            return "message-id"

        agent.controller.emit_agent_message = AsyncMock(
            side_effect=emit_agent_message,
        )

        def _tool_block():
            block = object.__new__(ToolUseBlock)
            block.id = "tool-background"
            block.name = "Bash"
            block.input = {
                "command": "sleep 1",
                "run_in_background": True,
            }
            return block

        class _Client:
            def receive_messages(self):
                async def _iterate():
                    assistant = AssistantMessage()
                    assistant.content = [_tool_block()]
                    yield assistant

                    started = TaskStartedMessage()
                    started.task_id = "task-background"
                    started.tool_use_id = "tool-background"
                    started.task_type = "local_bash"
                    yield started

                    completed = TaskNotificationMessage()
                    completed.task_id = "task-background"
                    completed.tool_use_id = "tool-background"
                    completed.status = "completed"
                    yield completed
                    store.fail = True
                    yield ResultMessage()
                    result_processed.set()
                    await release_receiver.wait()

                return _iterate()

        receiver = asyncio.create_task(
            agent._receive_messages(
                _Client(),
                "session-provenance-store-failure",
                "/tmp/work",
                context,
                composite_key=composite_key,
            )
        )
        await asyncio.wait_for(result_processed.wait(), timeout=1)

        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0][0], "✅ master 回归环境已就绪")
        self.assertFalse(agent._has_pending_requests(composite_key))
        self.assertIn(composite_key, agent._provenance_recovery_evidence)
        self.assertTrue(service.activities.has_completed_output("claude", composite_key))

        store.fail = False
        should_retry = await agent._flush_completed_activity_outputs(
            composite_key,
            context,
        )
        self.assertFalse(should_retry)
        self.assertFalse(service.activities.has_completed_output("claude", composite_key))
        self.assertFalse(service.activities.has_claimed_output("claude", composite_key))
        release_receiver.set()
        await asyncio.wait_for(receiver, timeout=1)
        self.assertFalse(service.activities.has_completed_output("claude", composite_key))

    async def test_detached_delivery_retries_while_receiver_stays_open(self):
        agent, service = _build_agent()
        agent.ACTIVITY_OUTPUT_FLUSH_GRACE_SECONDS = 0
        composite_key = "session-detached-live-retry:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_session_id": "sess-detached-live-retry",
            },
        )
        result_seen = asyncio.Event()
        retry_succeeded = asyncio.Event()
        release_receiver = asyncio.Event()
        attempts = 0

        async def emit_result(*_args, **_kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("temporary delivery failure")
            retry_succeeded.set()
            return DeliveryReceipt("message-id")

        agent.emit_result_message = AsyncMock(side_effect=emit_result)

        class _Client:
            def receive_messages(self):
                async def _iterate():
                    assistant = AssistantMessage()
                    assistant.content = [
                        TextBlock(text="Detached background result"),
                    ]
                    yield assistant
                    detached_result = ResultMessage()
                    detached_result.origin = {"kind": "task-notification"}
                    yield detached_result
                    result_seen.set()
                    await release_receiver.wait()

                return _iterate()

        receiver = asyncio.create_task(
            agent._receive_messages(
                _Client(),
                "sess-detached-live-retry",
                "/tmp/work",
                context,
                composite_key=composite_key,
            )
        )
        await asyncio.wait_for(result_seen.wait(), timeout=1)
        await asyncio.wait_for(retry_succeeded.wait(), timeout=1)

        self.assertFalse(receiver.done())
        self.assertEqual(attempts, 2)
        self.assertFalse(agent._has_pending_requests(composite_key))
        self.assertFalse(service.runtime_turn_active(composite_key))

        release_receiver.set()
        await asyncio.wait_for(receiver, timeout=1)

    async def test_delivered_detached_reply_ends_its_agent_initiated_turn(self):
        # A task-notification reply is detached output, so it cannot complete the
        # synthetic agent-initiated Turn itself. Unless retiring its owner ends
        # that Turn, the Session stays "delivering" and never admits the next one.
        # The Turn ends with the reply's own outcome, including a failure the
        # Result reports only through its structured error flag.
        for reply, result_is_error, expected_sent, expected_status in (
            (
                "Background verification finished",
                False,
                ["Background verification finished"],
                "idle",
            ),
            ("<silent>nothing new</silent>", False, [], "idle"),
            (
                "Background verification crashed",
                True,
                ["Background verification crashed"],
                "failed",
            ),
        ):
            with self.subTest(reply=reply):
                agent, service = _build_agent()
                client = _ActivityDeliveryClient()
                _install_activity_dispatcher(agent, client)
                controller = agent.controller
                controller.message_dispatcher = ConsolidatedMessageDispatcher(controller)
                controller.emit_agent_message = MethodType(Controller.emit_agent_message, controller)
                controller.mark_turn_complete = MethodType(Controller.mark_turn_complete, controller)
                controller.get_turn_sink = MethodType(Controller.get_turn_sink, controller)
                controller._session_id_from_context = lambda ctx: (
                    (ctx.platform_specific or {}).get("agent_session_id")
                )
                statuses: list[str] = []
                controller.set_agent_status = lambda _session_id, status: statuses.append(status)
                manager = SessionTurnManager(controller=controller)
                manager.flush_queue = AsyncMock(return_value=False)
                controller.session_turns = manager
                composite_key = "session-detached-turn-end:/tmp/work"
                context = MessageContext(
                    user_id="U1",
                    channel_id="C1",
                    platform="avibe",
                    platform_specific={
                        "agent_runtime_turn_key": composite_key,
                        "agent_session_id": "sess-detached-turn-end",
                    },
                )
                release_receiver = asyncio.Event()

                class _Client:
                    def receive_messages(self):
                        async def _iterate():
                            assistant = AssistantMessage()
                            assistant.content = [TextBlock(text=reply)]
                            yield assistant
                            detached_result = ResultMessage()
                            detached_result.result = reply
                            detached_result.is_error = result_is_error
                            detached_result.origin = {"kind": "task-notification"}
                            yield detached_result
                            await release_receiver.wait()

                        return _iterate()

                events: list[tuple[str, str]] = []
                with (
                    patch(
                        "core.inbox_events.bus.publish",
                        side_effect=lambda topic, payload: events.append(
                            (topic, (payload or {}).get("session_id"))
                        ),
                    ),
                    patch(
                        "core.message_dispatcher.persist_agent_message",
                        return_value={"id": "message-row"},
                    ),
                    patch("core.message_dispatcher.agent_message_exists", return_value=False),
                ):
                    receiver = asyncio.create_task(
                        agent._receive_messages(
                            _Client(),
                            "sess-detached-turn-end",
                            "/tmp/work",
                            context,
                            composite_key=composite_key,
                        )
                    )
                    # Settlement must precede receiver release, not meet a one-second latency target.
                    await asyncio.wait_for(
                        _wait_until(lambda: ("turn.end", "sess-detached-turn-end") in events),
                        timeout=10,
                    )

                    self.assertFalse(receiver.done())
                    self.assertIn(("turn.start", "sess-detached-turn-end"), events)
                    self.assertNotIn("sess-detached-turn-end", manager.in_flight)
                    self.assertEqual(client.sent, expected_sent)
                    self.assertEqual(statuses[-1:], [expected_status])
                    self.assertIsNone(
                        manager.get_turn_sink(resolve_turn_sink_key(controller, context))
                    )
                    self.assertEqual(agent._output_records_for_runtime(composite_key), [])
                    self.assertFalse(agent._has_pending_requests(composite_key))
                    self.assertFalse(service.runtime_turn_active(composite_key))

                    release_receiver.set()
                    await asyncio.wait_for(receiver, timeout=1)

    async def test_detached_activity_retry_keeps_terminal_text_and_owner_while_stream_is_open(
        self,
    ):
        agent, service = _build_agent()
        agent.ACTIVITY_OUTPUT_FLUSH_GRACE_SECONDS = 0.01
        composite_key = "session-detached-activity-live-retry:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_session_id": "sess-detached-activity-live-retry",
            },
        )
        followup_processed = asyncio.Event()
        release_receiver = asyncio.Event()
        allow_success = asyncio.Event()
        attempts: list[tuple[str, MessageOutput]] = []

        async def emit_result(_context, text, **kwargs):
            output = kwargs["output"]
            attempts.append((text, output))
            if not allow_success.is_set():
                return DeliveryReceipt(None)
            service.activities.settle_completed_output_batch(
                output,
                accepted_message_exists=True,
            )
            return DeliveryReceipt(f"message-{len(attempts)}")

        agent.emit_result_message = AsyncMock(side_effect=emit_result)
        class _Client:
            def receive_messages(self):
                async def _iterate():
                    started = TaskStartedMessage()
                    started.task_id = "task-live-retry"
                    started.tool_use_id = "tool-live-retry"
                    yield started

                    completed = TaskNotificationMessage()
                    completed.task_id = "task-live-retry"
                    completed.summary = "CLI summary"
                    completed.tool_use_id = "tool-live-retry"
                    yield completed

                    assistant = AssistantMessage()
                    assistant.content = [
                        TextBlock(text="ACTUAL ASSISTANT RESULT"),
                    ]
                    yield assistant

                    detached_result = ResultMessage()
                    detached_result.result = "CLI summary"
                    detached_result.origin = {"kind": "task-notification"}
                    yield detached_result

                    followup = AssistantMessage()
                    followup.content = [TextBlock(text="CLI summary")]
                    yield followup
                    followup_processed.set()
                    await release_receiver.wait()

                return _iterate()

        receiver = asyncio.create_task(
            agent._receive_messages(
                _Client(),
                "sess-detached-activity-live-retry",
                "/tmp/work",
                context,
                composite_key=composite_key,
            )
        )
        await asyncio.wait_for(followup_processed.wait(), timeout=1)
        self.assertIsNotNone(agent._output_record(composite_key, None, owner="activity"))
        self.assertTrue(agent._has_synthetic_delivery_pending(composite_key))
        self.assertTrue(service.runtime_turn_active(composite_key))

        await asyncio.sleep(0.03)
        self.assertGreaterEqual(len(attempts), 2)
        self.assertTrue(all(text == "ACTUAL ASSISTANT RESULT" for text, _ in attempts))
        self.assertTrue(agent._has_synthetic_delivery_pending(composite_key))

        allow_success.set()
        await asyncio.wait_for(
            asyncio.create_task(
                _wait_until(
                    lambda: agent._output_record(composite_key, None, owner="activity") is None
                )
            ),
            timeout=1,
        )
        self.assertFalse(agent._has_pending_requests(composite_key))
        self.assertFalse(service.runtime_turn_active(composite_key))
        self.assertFalse(service.activities.has_claimed_output("claude", composite_key))
        self.assertEqual(
            attempts[0][1].idempotency_key,
            attempts[-1][1].idempotency_key,
        )

        release_receiver.set()
        await asyncio.wait_for(receiver, timeout=1)

    async def test_receiver_error_keeps_detached_recovery_owner_until_retry_succeeds(
        self,
    ):
        agent, service = _build_agent()
        agent.ACTIVITY_OUTPUT_FLUSH_GRACE_SECONDS = 0.01
        composite_key = "session-detached-activity-error-recovery:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_session_id": "sess-detached-activity-error-recovery",
            },
        )
        allow_success = asyncio.Event()
        attempts: list[str] = []

        async def emit_result(_context, text, **kwargs):
            attempts.append(text)
            if not allow_success.is_set():
                return DeliveryReceipt(None)
            service.activities.settle_completed_output_batch(
                kwargs["output"],
                accepted_message_exists=True,
            )
            return DeliveryReceipt("message-id")

        agent.emit_result_message = AsyncMock(side_effect=emit_result)

        class _Client:
            def receive_messages(self):
                async def _iterate():
                    started = TaskStartedMessage()
                    started.task_id = "task-error-recovery"
                    yield started

                    completed = TaskNotificationMessage()
                    completed.task_id = "task-error-recovery"
                    completed.summary = "CLI summary"
                    yield completed

                    assistant = AssistantMessage()
                    assistant.content = [
                        TextBlock(text="ACTUAL ASSISTANT RESULT"),
                    ]
                    yield assistant

                    detached_result = ResultMessage()
                    detached_result.result = "CLI summary"
                    detached_result.origin = {"kind": "task-notification"}
                    yield detached_result
                    raise RuntimeError("receiver transport failed")

                return _iterate()

        receiver = asyncio.create_task(
            agent._receive_messages(
                _Client(),
                "sess-detached-activity-error-recovery",
                "/tmp/work",
                context,
                composite_key=composite_key,
            )
        )
        await asyncio.wait_for(receiver, timeout=1)

        self.assertTrue(attempts)
        self.assertIsNotNone(agent._output_record(composite_key, None, owner="activity"))
        self.assertTrue(agent._has_synthetic_delivery_pending(composite_key))
        self.assertTrue(agent._has_pending_requests(composite_key))
        self.assertTrue(service.runtime_turn_active(composite_key))
        self.assertEqual(attempts[0], "ACTUAL ASSISTANT RESULT")
        self.assertEqual(agent.controller.emit_agent_message.await_count, 0)

        recovery_task = agent._activity_flush_tasks.pop(composite_key, None)
        if recovery_task is not None:
            recovery_task.cancel()
            await asyncio.gather(recovery_task, return_exceptions=True)
        allow_success.set()
        self.assertFalse(
            await agent._flush_detached_activity_output(composite_key, context)
        )
        self.assertFalse(agent._has_pending_requests(composite_key))
        self.assertFalse(service.runtime_turn_active(composite_key))
        self.assertFalse(service.activities.has_claimed_output("claude", composite_key))

    async def test_eof_keeps_detached_recovery_owner_after_persistent_retry_failure(
        self,
    ):
        agent, service = _build_agent()
        agent.ACTIVITY_OUTPUT_FLUSH_GRACE_SECONDS = 0.01
        composite_key = "session-detached-activity-eof-recovery:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_session_id": "sess-detached-activity-eof-recovery",
            },
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-detached-activity-eof-recovery",
            activity_id="task-eof-recovery",
            kind="local_agent",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-eof-recovery",
            status="completed",
            metadata={"summary": "CLI summary"},
            expects_output=True,
        )
        allow_success = asyncio.Event()
        attempts: list[str] = []

        async def emit_result(_context, text, **kwargs):
            attempts.append(text)
            if not allow_success.is_set():
                raise RuntimeError("persistent delivery failure")
            service.activities.settle_completed_output_batch(
                kwargs["output"],
                accepted_message_exists=True,
            )
            return DeliveryReceipt("message-id")

        agent.emit_result_message = AsyncMock(side_effect=emit_result)

        class _Client:
            def receive_messages(self):
                async def _iterate():
                    assistant = AssistantMessage()
                    assistant.content = [
                        TextBlock(text="ACTUAL ASSISTANT RESULT"),
                    ]
                    yield assistant

                    detached_result = ResultMessage()
                    detached_result.result = "CLI summary"
                    detached_result.origin = {"kind": "task-notification"}
                    yield detached_result

                return _iterate()

        await agent._receive_messages(
            _Client(),
            "sess-detached-activity-eof-recovery",
            "/tmp/work",
            context,
            composite_key=composite_key,
        )

        self.assertGreaterEqual(len(attempts), 2)
        self.assertTrue(agent._has_synthetic_delivery_pending(composite_key))
        self.assertTrue(agent._has_pending_requests(composite_key))
        self.assertTrue(service.runtime_turn_active(composite_key))
        self.assertEqual(attempts[0], "ACTUAL ASSISTANT RESULT")
        self.assertTrue(service.activities.has_claimed_output("claude", composite_key))

        recovery_task = agent._activity_flush_tasks.pop(composite_key, None)
        if recovery_task is not None:
            recovery_task.cancel()
            await asyncio.gather(recovery_task, return_exceptions=True)
        allow_success.set()
        self.assertFalse(
            await agent._flush_detached_activity_output(composite_key, context)
        )
        self.assertFalse(agent._has_pending_requests(composite_key))
        self.assertFalse(agent._has_synthetic_delivery_pending(composite_key))
        self.assertFalse(service.runtime_turn_active(composite_key))
        self.assertFalse(service.activities.has_claimed_output("claude", composite_key))

    async def test_missing_origin_with_competing_activity_stays_detached(self):
        agent, service = _build_agent()
        composite_key = "session-ambiguous-origin:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_session_id": "sess-ambiguous-origin",
                "turn_token": "human-turn",
            },
        )
        request = SimpleNamespace(
            context=SimpleNamespace(
                platform_specific={"turn_token": "human-turn"},
            )
        )
        agent._pending_requests[composite_key] = [request]
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-ambiguous-origin",
            activity_id="unrelated-task",
            kind="local_agent",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="unrelated-task",
            status="completed",
            metadata={"summary": "Unrelated task finished"},
            expects_output=True,
        )
        result_seen = asyncio.Event()
        release_receiver = asyncio.Event()

        class ResultMessage:
            subtype = "success"
            result = "Legacy result without provenance"
            duration_ms = 1
            origin = None

        class _Client:
            def receive_messages(self):
                async def _iterate():
                    assistant = AssistantMessage()
                    tool = object.__new__(ToolUseBlock)
                    tool.id = "tool-ambiguous"
                    tool.name = "Bash"
                    tool.input = {"command": "echo ambiguous"}
                    assistant.content = [tool]
                    yield assistant
                    yield ResultMessage()
                    result_seen.set()
                    await release_receiver.wait()

                return _iterate()

        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt("message-id"))
        receiver = asyncio.create_task(
            agent._receive_messages(
                _Client(),
                "sess-ambiguous-origin",
                "/tmp/work",
                context,
                composite_key=composite_key,
            )
        )
        await asyncio.wait_for(result_seen.wait(), timeout=1)

        self.assertEqual(agent._result_owner(composite_key, ResultMessage()), "detached")
        self.assertTrue(agent._has_pending_requests(composite_key))
        agent.emit_result_message.assert_not_awaited()
        detached_calls = [
            call
            for call in agent.controller.emit_agent_message.await_args_list
            if call.kwargs.get("output") is not None
        ]
        self.assertEqual(len(detached_calls), 1)
        self.assertTrue(detached_calls[0].kwargs["output"].detached)

        release_receiver.set()
        await asyncio.wait_for(receiver, timeout=1)

    async def test_detached_unsolicited_error_keeps_sdk_failure_text(self):
        agent, service = _build_agent()
        composite_key = "session-detached-unsolicited-error:/tmp/work"
        context = SimpleNamespace(
            platform_specific={"agent_session_id": "sess-detached-unsolicited-error"}
        )
        agent._detached_phase(composite_key).text = "Earlier assistant text"
        agent.emit_result_message = _dispatcher_owned_emit(service)

        class ResultMessage:
            subtype = "error_during_execution"
            result = "Bash exited with status 1"
            duration_ms = 1

        class _Client:
            def receive_messages(self):
                async def _iterate():
                    yield ResultMessage()

                return _iterate()

        await agent._receive_messages(
            _Client(),
            "session-detached-unsolicited-error",
            "/tmp/work",
            context,
            composite_key=composite_key,
        )

        agent.emit_result_message.assert_awaited_once()
        self.assertEqual(
            agent.emit_result_message.await_args.args[1],
            "Bash exited with status 1",
        )

    async def test_detached_activity_result_does_not_clear_new_turn_foreground_state(self):
        agent, service = _build_agent()
        composite_key = "session-detached-keeps-foreground:/tmp/work"
        context = SimpleNamespace(
            platform_specific={"agent_session_id": "sess-detached-keeps-foreground"}
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-detached-keeps-foreground",
            activity_id="task-older-turn",
            kind="local_agent",
            turn_id="older-turn",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-older-turn",
            status="completed",
            expects_output=True,
        )
        agent._retain_activity_output_record(
            composite_key, service.activities.claim_completed_output_batch("claude", composite_key),
        )
        agent._foreground_tool_use_ids[composite_key] = {"toolu_new_turn"}
        agent._turns_with_foreground_tools.add(composite_key)
        agent._emit_activity_result = AsyncMock()
        result_processed = asyncio.Event()
        release_receiver = asyncio.Event()

        class _Client:
            def receive_messages(self):
                async def _iterate():
                    yield ResultMessage()
                    result_processed.set()
                    await release_receiver.wait()

                return _iterate()

        receiver = asyncio.create_task(
            agent._receive_messages(
                _Client(),
                "session-detached-keeps-foreground",
                "/tmp/work",
                context,
                composite_key=composite_key,
            )
        )
        try:
            await asyncio.wait_for(result_processed.wait(), timeout=1)
            self.assertEqual(
                agent._foreground_tool_use_ids[composite_key],
                {"toolu_new_turn"},
            )
            self.assertIn(composite_key, agent._turns_with_foreground_tools)
        finally:
            release_receiver.set()
            await receiver

    async def test_detached_foreground_tool_does_not_poison_next_pending_turn(self):
        agent, service = _build_agent()
        agent._adopt_pending_turn_token = ClaudeAgent._adopt_pending_turn_token
        composite_key = "session-detached-tool-then-user:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={"agent_session_id": "sess-detached-tool-then-user"},
        )
        next_request = SimpleNamespace(
            context=SimpleNamespace(
                platform_specific={
                    "task_trigger_kind": "agent_run",
                    "task_execution_id": "run-next",
                    "turn_token": "turn-next",
                }
            )
        )
        agent._detached_phase(composite_key)
        agent.emit_result_message = _dispatcher_owned_emit(service)

        def _content_block(block_type, **values):
            block = object.__new__(block_type)
            for name, value in values.items():
                setattr(block, name, value)
            return block

        class ResultMessage:
            subtype = "success"
            duration_ms = 1

            def __init__(self, result):
                self.result = result

        class _Client:
            def receive_messages(self):
                async def _iterate():
                    tool_message = AssistantMessage()
                    tool_message.content = [
                        _content_block(
                            ToolUseBlock,
                            id="toolu_detached",
                            name="Bash",
                            input={
                                "command": "git push",
                                "description": "Push branch, confirm repo",
                            },
                        )
                    ]
                    yield tool_message

                    started = TaskStartedMessage()
                    started.task_id = "task-detached-tool"
                    started.tool_use_id = "toolu_detached"
                    started.task_type = "local_bash"
                    started.data = {}
                    yield started

                    completed = TaskNotificationMessage()
                    completed.task_id = "task-detached-tool"
                    completed.status = "completed"
                    completed.summary = "Push branch, confirm repo"
                    completed.data = {}
                    yield completed

                    yield ResultMessage("Push branch, confirm repo")
                    agent._pending_requests[composite_key] = [next_request]
                    yield ResultMessage("Actual next-turn answer")

                return _iterate()

        await agent._receive_messages(
            _Client(),
            "session-detached-tool-then-user",
            "/tmp/work",
            context,
            composite_key=composite_key,
        )

        self.assertEqual(agent.emit_result_message.await_count, 2)
        first_text = agent.emit_result_message.await_args_list[0].args[1]
        second_text = agent.emit_result_message.await_args_list[1].args[1]
        self.assertIn("<silent>", first_text)
        self.assertNotIn("Push branch, confirm repo", first_text)
        self.assertEqual(second_text, "Actual next-turn answer")
        self.assertFalse(
            service.activities.has_completed_output("claude", composite_key)
        )

    async def test_detached_activity_error_keeps_sdk_failure_text(self):
        agent, service = _build_agent()
        composite_key = "session-detached-error:/tmp/work"
        context = SimpleNamespace(
            platform_specific={"agent_session_id": "sess-detached-error"}
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-detached-error",
            activity_id="task-detached-error",
            kind="local_agent",
            turn_id="origin-turn",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-detached-error",
            status="completed",
            expects_output=True,
        )
        activities = service.activities.claim_completed_output_batch(
            "claude",
            composite_key,
        )
        agent._retain_activity_output_record(
            composite_key, activities, text="Earlier assistant text",
        )
        agent._emit_activity_result = AsyncMock()

        class ResultMessage:
            subtype = "error_during_execution"
            result = "Bash exited with status 1"
            duration_ms = 1

        class _Client:
            def receive_messages(self):
                async def _iterate():
                    yield ResultMessage()

                return _iterate()

        await agent._receive_messages(
            _Client(),
            "session-detached-error",
            "/tmp/work",
            context,
            composite_key=composite_key,
        )

        agent._emit_activity_result.assert_awaited_once()
        self.assertEqual(
            agent._emit_activity_result.await_args.args[2],
            "Bash exited with status 1",
        )

    async def test_foreground_tool_without_text_settles_silently(self):
        agent, _service = _build_agent()
        composite_key = "session-textless-tool:/tmp/work"
        agent._turns_with_foreground_tools.add(composite_key)

        selected = agent._select_terminal_text(
            composite_key,
            "Push branch, confirm repo",
        )
        self.assertIn("<silent>", selected)
        self.assertNotIn("Push branch, confirm repo", selected)

        context = SimpleNamespace(platform_specific={})
        await agent.emit_result_message(context, selected, duration_ms=1000)

        agent.controller.emit_agent_message.assert_awaited_once()
        self.assertEqual(agent.controller.emit_agent_message.await_args.args[2], "")
        self.assertNotIn(
            "result_footer",
            agent.controller.emit_agent_message.await_args.kwargs,
        )

    def test_foreground_tool_failure_does_not_settle_owned_run(self):
        agent, service = _build_agent()
        composite_key = "session-foreground-failure:/tmp/work"
        context = SimpleNamespace(
            platform_specific={
                "task_trigger_kind": "agent_run",
                "task_execution_id": "run-foreground-failure",
                "turn_token": "turn-foreground-failure",
            }
        )
        agent._pending_requests[composite_key] = [SimpleNamespace(context=context)]
        tool_block = object.__new__(ToolUseBlock)
        tool_block.id = "toolu_failure"
        tool_block.name = "Bash"
        tool_block.input = {
            "command": "false",
            "description": "Run failing probe",
        }
        agent._track_tool_activity_mode(composite_key, tool_block)
        on_terminal = Mock()
        service.on_activity_terminal = on_terminal

        started = TaskStartedMessage()
        started.task_id = "task-failure"
        started.description = "Run failing probe"
        started.tool_use_id = "toolu_failure"
        started.task_type = "local_bash"
        started.data = {}
        self.assertTrue(
            agent._handle_activity_message(started, composite_key, context)
        )

        failed = TaskNotificationMessage()
        failed.task_id = "task-failure"
        failed.status = "failed"
        failed.summary = "Run failing probe"
        failed.tool_use_id = "toolu_failure"
        failed.data = {}
        self.assertTrue(
            agent._handle_activity_message(failed, composite_key, context)
        )

        on_terminal.assert_not_called()
        self.assertFalse(service.activities.has_completed_output("claude", composite_key))
        self.assertEqual(
            service.activities.active_for_runtime("claude", composite_key),
            [],
        )

    async def test_receiver_exit_clears_foreground_tool_state(self):
        agent, _service = _build_agent()
        composite_key = "session-dead-receiver:/tmp/work"
        context = SimpleNamespace(
            platform_specific={"agent_session_id": "sess-dead-receiver"}
        )
        agent._foreground_tool_use_ids[composite_key] = {"toolu_stale"}
        agent._turns_with_foreground_tools.add(composite_key)

        class _Client:
            def receive_messages(self):
                async def _iterate():
                    if False:
                        yield None

                return _iterate()

        await agent._receive_messages(
            _Client(),
            "session-dead-receiver",
            "/tmp/work",
            context,
            composite_key=composite_key,
        )

        self.assertNotIn(composite_key, agent._foreground_tool_use_ids)
        self.assertNotIn(composite_key, agent._turns_with_foreground_tools)

    async def test_empty_error_result_uses_last_assistant_diagnostic(self):
        agent, _service = _build_agent()
        composite_key = "session-empty-error:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform_specific={"agent_session_id": "sess-empty-error"},
        )
        agent._pending_requests[composite_key] = [SimpleNamespace(context=context)]
        agent._last_assistant_text[composite_key] = "Detailed provider diagnostic"
        agent._handle_terminal_failure_result = AsyncMock(return_value=True)

        class ResultMessage:
            subtype = "error_during_execution"
            result = None
            duration_ms = 1

        class _Client:
            def receive_messages(self):
                async def _iterate():
                    yield ResultMessage()

                return _iterate()

        client = _Client()
        await agent._receive_messages(
            client,
            "session-empty-error",
            "/tmp/work",
            context,
            composite_key=composite_key,
        )

        agent._handle_terminal_failure_result.assert_awaited_once_with(
            client,
            context,
            composite_key,
            ANY,
            "Detailed provider diagnostic",
        )

    async def test_summaryless_completed_activity_settles_silently(self):
        agent, service = _build_agent()
        composite_key = "session-silent-activity:/tmp/work"
        context = SimpleNamespace(
            platform_specific={"agent_session_id": "sess-silent-activity"}
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-silent-activity",
            activity_id="task-silent",
            kind="local_agent",
            turn_id="origin-turn",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-silent",
            status="completed",
            expects_output=True,
        )
        agent.emit_result_message = AsyncMock()
        agent.controller.emit_agent_message = _dispatcher_owned_emit(
            service,
            message_id=None,
        )

        should_retry = await agent._flush_completed_activity_outputs(
            composite_key,
            context,
        )

        self.assertFalse(should_retry)
        agent.emit_result_message.assert_not_awaited()
        agent.controller.emit_agent_message.assert_awaited_once()
        silent_call = agent.controller.emit_agent_message.await_args
        self.assertEqual(silent_call.args[:3], (context, "result", ""))
        output = silent_call.kwargs["output"]
        self.assertTrue(output.detached)
        self.assertFalse(output.completes_turn)
        self.assertTrue(output.completes_run)
        self.assertFalse(service.activities.has_completed_output("claude", composite_key))

    async def test_silent_only_completed_activity_settles_without_retry(self):
        agent, service = _build_agent()
        composite_key = "session-silent-directive:/tmp/work"
        context = SimpleNamespace(
            platform_specific={"agent_session_id": "sess-silent-directive"}
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-silent-directive",
            activity_id="task-silent",
            kind="local_agent",
            turn_id="origin-turn",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-silent",
            status="completed",
            metadata={"summary": "<silent>no visible follow-up</silent>"},
            expects_output=True,
        )
        agent.emit_result_message = AsyncMock()
        agent.controller.emit_agent_message = _dispatcher_owned_emit(
            service,
            message_id=None,
        )

        should_retry = await agent._flush_completed_activity_outputs(
            composite_key,
            context,
        )

        self.assertFalse(should_retry)
        agent.emit_result_message.assert_not_awaited()
        silent_call = agent.controller.emit_agent_message.await_args
        self.assertEqual(silent_call.args[:3], (context, "result", ""))
        self.assertFalse(service.activities.has_completed_output("claude", composite_key))

    async def test_timed_flush_keeps_activity_for_a_newer_pending_turn(self):
        agent, service = _build_agent()
        composite_key = "session-deferred-flush:/tmp/work"
        pending_context = SimpleNamespace(platform_specific={"turn_token": "newer-turn"})
        agent._pending_requests[composite_key] = [SimpleNamespace(context=pending_context)]
        context = SimpleNamespace(platform_specific={"agent_session_id": "sess-deferred"})
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-deferred",
            activity_id="task-690",
            kind="local_agent",
            turn_id="origin-turn",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-690",
            status="completed",
            metadata={"summary": "Background verification finished"},
            expects_output=True,
        )
        agent.emit_result_message = AsyncMock()

        should_retry = await agent._flush_completed_activity_outputs(composite_key, context)

        self.assertTrue(should_retry)
        agent.emit_result_message.assert_not_awaited()
        claimed = service.activities.claim_completed_output("claude", composite_key)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.turn_id, "origin-turn")

    async def test_pending_turn_deferral_reuses_normal_activity_grace(self):
        agent, _service = _build_agent()
        real_sleep = asyncio.sleep
        delays = []

        async def record_sleep(delay):
            delays.append(delay)
            await real_sleep(0)

        flush = AsyncMock(side_effect=[True, False])
        with (
            patch("modules.agents.claude_agent.asyncio.sleep", side_effect=record_sleep),
            patch.object(agent, "_flush_completed_activity_outputs", flush),
        ):
            agent._schedule_completed_activity_flush(
                "session-deferred-cadence:/tmp/work",
                SimpleNamespace(platform_specific={}),
            )
            for _ in range(20):
                if not agent._activity_flush_tasks:
                    break
                await real_sleep(0)

        self.assertEqual(flush.await_count, 2)
        self.assertEqual(
            delays,
            [
                agent.ACTIVITY_OUTPUT_FLUSH_GRACE_SECONDS,
                agent.ACTIVITY_OUTPUT_FLUSH_GRACE_SECONDS,
            ],
        )

    async def test_delivered_activity_settles_runs_before_consume_and_sends_once(self):
        agent, service = _build_agent()
        client = _ActivityDeliveryClient()
        _install_activity_dispatcher(agent, client)
        events = []
        composite_key = "session-unpersisted-output:/tmp/work"
        context = MessageContext(
            user_id="U1",
            channel_id="C1",
            platform="discord",
            platform_specific={"agent_session_id": "sess-unpersisted"},
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-unpersisted",
            activity_id="task-delivered",
            kind="local_agent",
            run_id="run-origin",
            metadata={"run_ids": ["run-origin", "run-linked"]},
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-delivered",
            status="completed",
            metadata={"summary": "Background verification finished"},
            expects_output=True,
        )

        class _Store:
            def get_run(self, _run_id):
                return {"status": "running"}

            def record_run_output(self, run_id, **_kwargs):
                events.append(("run", run_id))

            def close(self):
                pass

        original_settle = service.activities.settle_completed_output_batch

        def record_settle(output, **kwargs):
            settled = original_settle(output, **kwargs)
            if settled:
                events.extend(("ack", activity_id) for activity_id in output.activity_ids)
            return settled

        with (
            patch("core.message_dispatcher.persist_agent_message", return_value=None),
            patch("core.message_dispatcher.agent_message_exists", return_value=False),
            patch(
                "core.message_dispatcher.SQLiteBackgroundTaskStore",
                return_value=_Store(),
            ),
            patch.object(
                service.activities,
                "settle_completed_output_batch",
                side_effect=record_settle,
            ),
        ):
            self.assertFalse(
                await agent._flush_completed_activity_outputs(composite_key, context)
            )
            self.assertFalse(
                await agent._flush_completed_activity_outputs(composite_key, context)
            )

        self.assertEqual(client.sent, ["Background verification finished"])
        self.assertEqual(
            events,
            [
                ("run", "run-origin"),
                ("run", "run-linked"),
                ("ack", "task-delivered"),
            ],
        )
        self.assertFalse(service.activities.has_completed_output("claude", composite_key))

    async def test_delivered_activity_ack_failure_does_not_block_later_turn(self):
        agent, service = _build_agent()
        client = _ActivityDeliveryClient()
        _install_activity_dispatcher(agent, client)
        composite_key = "session-ack-failure:/tmp/work"
        context = MessageContext(
            user_id="U1",
            channel_id="C1",
            platform="discord",
            platform_specific={"agent_session_id": "sess-ack-failure"},
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-ack-failure",
            activity_id="task-delivered",
            kind="local_agent",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-delivered",
            status="completed",
            metadata={"summary": "Background verification finished"},
            expects_output=True,
        )
        waiter = asyncio.create_task(agent._wait_for_activity_output(composite_key))
        await asyncio.sleep(0)
        self.assertFalse(waiter.done())

        terminal_writes = []
        persist_activity = service.activities._persist_activity

        def fail_terminal_write(activity, *, phase):
            if phase != TERMINAL_SNAPSHOT_PHASE:
                return persist_activity(activity, phase=phase)
            terminal_writes.append((activity, phase))
            raise RuntimeError("terminal activity store unavailable")

        with (
            patch(
                "core.message_dispatcher.persist_agent_message",
                return_value={"id": "accepted-message"},
            ),
            patch("core.message_dispatcher.agent_message_exists", return_value=False),
            patch.object(
                service.activities,
                "_delete_activity",
                side_effect=RuntimeError("activity store unavailable"),
            ),
            patch.object(
                service.activities,
                "_persist_activity",
                side_effect=fail_terminal_write,
            ),
        ):
            self.assertFalse(
                await agent._flush_completed_activity_outputs(composite_key, context)
            )

        self.assertFalse(service.activities.has_completed_output("claude", composite_key))
        self.assertEqual(len(terminal_writes), 1)
        terminal_activity, phase = terminal_writes[0]
        self.assertEqual(terminal_activity.status, "completed")
        self.assertEqual(
            phase,
            TERMINAL_SNAPSHOT_PHASE,
        )
        await asyncio.wait_for(waiter, timeout=0.1)
        self.assertEqual(client.sent, ["Background verification finished"])

    async def test_missing_message_and_terminal_write_failure_stays_fail_closed(self):
        agent, service = _build_agent()
        client = _ActivityDeliveryClient()
        _install_activity_dispatcher(agent, client)
        composite_key = "session-terminal-write-failure:/tmp/work"
        context = MessageContext(
            user_id="U1",
            channel_id="C1",
            platform="discord",
            platform_specific={"agent_session_id": "sess-terminal-write-failure"},
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-terminal-write-failure",
            activity_id="task-terminal-write-failure",
            kind="local_agent",
            run_id="run-origin",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-terminal-write-failure",
            status="completed",
            metadata={"summary": "Background verification finished"},
            expects_output=True,
        )
        terminal_settlements = []
        agent.controller.scheduled_task_service = SimpleNamespace(
            settle_activity_runs=lambda activity: terminal_settlements.append(
                (activity.id, activity.status)
            )
        )

        class _Store:
            def get_run(self, _run_id):
                return {"status": "running"}

            def record_run_output(self, _run_id, **_kwargs):
                raise RuntimeError("run store unavailable")

            def close(self):
                pass

        acknowledge = Mock(wraps=service.activities.ack_completed_output)
        persist_activity = service.activities._persist_activity

        def fail_terminal_write(activity, *, phase):
            if phase != TERMINAL_SNAPSHOT_PHASE:
                return persist_activity(activity, phase=phase)
            raise RuntimeError("terminal activity store unavailable")

        with (
            patch("core.message_dispatcher.persist_agent_message", return_value=None),
            patch("core.message_dispatcher.agent_message_exists", return_value=False),
            patch("core.message_dispatcher.SQLiteBackgroundTaskStore", return_value=_Store()),
            patch.object(
                service.activities,
                "_persist_activity",
                side_effect=fail_terminal_write,
            ),
            patch.object(
                service.activities,
                "_delete_activity",
                side_effect=RuntimeError("activity delete unavailable"),
            ),
            patch.object(
                service.activities,
                "ack_completed_output",
                acknowledge,
            ),
        ):
            self.assertFalse(
                await agent._flush_completed_activity_outputs(composite_key, context)
            )
            self.assertFalse(
                await agent._flush_completed_activity_outputs(composite_key, context)
            )

        self.assertEqual(client.sent, ["Background verification finished"])
        acknowledge.assert_not_called()
        self.assertTrue(service.activities.has_completed_output("claude", composite_key))
        self.assertIsNone(
            service.activities.claim_completed_output("claude", composite_key)
        )
        self.assertEqual(
            terminal_settlements,
            [("task-terminal-write-failure", "failed")],
        )

    async def test_missing_evidence_and_run_failure_terminally_discards_once(self):
        agent, service = _build_agent()
        client = _ActivityDeliveryClient()
        _install_activity_dispatcher(agent, client)
        composite_key = "session-compound-failure:/tmp/work"
        context = MessageContext(
            user_id="U1",
            channel_id="C1",
            platform="discord",
            platform_specific={"agent_session_id": "sess-compound-failure"},
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-compound-failure",
            activity_id="task-compound-failure",
            kind="local_agent",
            run_id="run-origin",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-compound-failure",
            status="completed",
            metadata={"summary": "Background verification finished"},
            expects_output=True,
        )
        terminal_settlements = []
        agent.controller.scheduled_task_service = SimpleNamespace(
            settle_activity_runs=lambda activity: terminal_settlements.append(
                (activity.id, activity.status)
            )
        )
        terminal_snapshots = []
        original_persist = service.activities._persist_activity

        def record_terminal(activity, *, phase):
            terminal_snapshots.append((activity, phase))
            return original_persist(activity, phase=phase)

        class _Store:
            def get_run(self, _run_id):
                return {"status": "running"}

            def record_run_output(self, _run_id, **_kwargs):
                raise RuntimeError("run store unavailable")

            def close(self):
                pass

        with (
            patch("core.message_dispatcher.persist_agent_message", return_value=None),
            patch("core.message_dispatcher.agent_message_exists", return_value=False),
            patch("core.message_dispatcher.SQLiteBackgroundTaskStore", return_value=_Store()),
            patch.object(
                service.activities,
                "_persist_activity",
                side_effect=record_terminal,
            ),
        ):
            self.assertFalse(
                await agent._flush_completed_activity_outputs(composite_key, context)
            )
            self.assertFalse(
                await agent._flush_completed_activity_outputs(composite_key, context)
            )

        self.assertEqual(client.sent, ["Background verification finished"])
        self.assertFalse(service.activities.has_completed_output("claude", composite_key))
        failed, phase = terminal_snapshots[-1]
        self.assertEqual(failed.status, "failed")
        self.assertEqual(phase, TERMINAL_SNAPSHOT_PHASE)
        self.assertIn(
            "delivered_output_local_settlement_failed",
            failed.metadata["terminal_error"],
        )
        self.assertEqual(
            terminal_settlements,
            [("task-compound-failure", "failed")],
        )

    async def test_nondurable_delivery_retries_only_local_settlement_in_process(self):
        agent, service = _build_agent()
        client = _ActivityDeliveryClient()
        _install_activity_dispatcher(agent, client)
        composite_key = "session-local-settlement-retry:/tmp/work"
        context = MessageContext(
            user_id="U1",
            channel_id="C1",
            platform="discord",
            platform_specific={"agent_session_id": "sess-local-settlement-retry"},
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-local-settlement-retry",
            activity_id="task-local-settlement-retry",
            kind="local_agent",
            run_id="run-origin",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-local-settlement-retry",
            status="completed",
            metadata={"summary": "Background verification finished"},
            expects_output=True,
        )
        terminal_attempts = []

        def settle_activity_runs(activity):
            terminal_attempts.append((activity.id, activity.status))
            if len(terminal_attempts) == 1:
                raise RuntimeError("terminal Run store unavailable")

        agent.controller.scheduled_task_service = SimpleNamespace(
            settle_activity_runs=settle_activity_runs
        )

        class _Store:
            def get_run(self, _run_id):
                return {"status": "running"}

            def record_run_output(self, _run_id, **_kwargs):
                raise RuntimeError("run store unavailable")

            def close(self):
                pass

        with (
            patch("core.message_dispatcher.persist_agent_message", return_value=None),
            patch("core.message_dispatcher.agent_message_exists", return_value=None),
            patch("core.message_dispatcher.SQLiteBackgroundTaskStore", return_value=_Store()),
        ):
            self.assertTrue(
                await agent._flush_completed_activity_outputs(composite_key, context)
            )
            self.assertTrue(
                service.activities.has_completed_output("claude", composite_key)
            )
            self.assertFalse(
                await agent._flush_completed_activity_outputs(composite_key, context)
            )

        self.assertEqual(client.sent, ["Background verification finished"])
        self.assertEqual(
            terminal_attempts,
            [
                ("task-local-settlement-retry", "failed"),
                ("task-local-settlement-retry", "failed"),
            ],
        )
        self.assertFalse(
            service.activities.has_completed_output("claude", composite_key)
        )

    async def test_durable_activity_run_settlement_retries_without_redelivery(self):
        agent, service = _build_agent()
        client = _ActivityDeliveryClient()
        _install_activity_dispatcher(agent, client)
        composite_key = "session-durable-settlement:/tmp/work"
        context = MessageContext(
            user_id="U1",
            channel_id="C1",
            platform="discord",
            platform_specific={"agent_session_id": "sess-durable-settlement"},
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-durable-settlement",
            activity_id="task-durable-settlement",
            kind="local_agent",
            run_id="run-origin",
        )
        completed = service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-durable-settlement",
            status="completed",
            metadata={"summary": "Background verification finished"},
            expects_output=True,
        )
        self.assertIsNotNone(completed)
        durable = False
        run_attempts = []

        def persist(*_args, **_kwargs):
            nonlocal durable
            durable = True
            return {"id": "message-row"}

        class _Store:
            def get_run(self, _run_id):
                return {"status": "running"}

            def record_run_output(self, run_id, **_kwargs):
                run_attempts.append(run_id)
                if len(run_attempts) == 1:
                    raise RuntimeError("run store unavailable")

            def close(self):
                pass

        with (
            patch("core.message_dispatcher.persist_agent_message", side_effect=persist),
            patch(
                "core.message_dispatcher.agent_message_exists",
                side_effect=lambda *_args: durable,
            ),
            patch("core.message_dispatcher.SQLiteBackgroundTaskStore", return_value=_Store()),
        ):
            with self.assertRaises(ActivityOutputDeliveryError) as raised:
                await agent._flush_completed_activity_outputs(composite_key, context)
            self.assertTrue(raised.exception.delivered)
            self.assertTrue(raised.exception.durable)
            self.assertTrue(
                service.activities.has_completed_output("claude", composite_key)
            )

            self.assertFalse(
                await agent._flush_completed_activity_outputs(composite_key, context)
            )

        self.assertEqual(client.sent, ["Background verification finished"])
        self.assertEqual(run_attempts, ["run-origin", "run-origin"])
        self.assertEqual(completed.status, "completed")
        self.assertFalse(service.activities.has_completed_output("claude", composite_key))

    async def test_undelivered_activity_retries_until_transport_succeeds(self):
        agent, service = _build_agent()
        client = _ActivityDeliveryClient(fail_delivery=True)
        _install_activity_dispatcher(agent, client)
        composite_key = "session-delivery-retry:/tmp/work"
        context = MessageContext(
            user_id="U1",
            channel_id="C1",
            platform="discord",
            platform_specific={"agent_session_id": "sess-delivery-retry"},
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-delivery-retry",
            activity_id="task-undelivered",
            kind="local_agent",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-undelivered",
            status="completed",
            metadata={"summary": "Background verification finished"},
            expects_output=True,
        )

        with (
            patch(
                "core.message_dispatcher.persist_agent_message",
                return_value={"id": "message-row"},
            ),
            patch("core.message_dispatcher.agent_message_exists", return_value=False),
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "not durably persisted or delivered",
            ):
                await agent._flush_completed_activity_outputs(composite_key, context)
            self.assertTrue(
                service.activities.has_completed_output("claude", composite_key)
            )

            client.fail_delivery = False
            self.assertFalse(
                await agent._flush_completed_activity_outputs(composite_key, context)
            )

        self.assertEqual(client.sent, ["Background verification finished"])
        self.assertFalse(service.activities.has_completed_output("claude", composite_key))

    async def test_timed_flush_defers_prequeued_same_turn_batch_until_result(self):
        agent, service = _build_agent()
        composite_key = "session-batched-flush:/tmp/work"
        pending_request = SimpleNamespace(
            context=SimpleNamespace(
                platform_specific={"turn_token": "origin-turn"},
            ),
            output_activities=[],
        )
        agent._pending_requests[composite_key] = [pending_request]
        context = SimpleNamespace(
            platform_specific={"agent_session_id": "sess-batched-flush"},
        )
        agent.emit_result_message = _dispatcher_owned_emit(service)

        for activity_id in ("task-build", "task-rebuild"):
            service.activities.start(
                backend="claude",
                runtime_key=composite_key,
                session_id="sess-batched-flush",
                activity_id=activity_id,
                kind="local_bash",
                turn_id="origin-turn",
            )
            service.activities.complete(
                backend="claude",
                runtime_key=composite_key,
                activity_id=activity_id,
                status="completed",
                metadata={"summary": f"{activity_id} finished"},
                expects_output=True,
            )

        should_retry = await agent._flush_completed_activity_outputs(
            composite_key,
            context,
        )

        self.assertTrue(should_retry)
        agent.emit_result_message.assert_not_awaited()
        self.assertTrue(service.activities.has_completed_output("claude", composite_key))
        self.assertEqual(pending_request.output_activities, [])

    async def test_detached_activity_output_retains_claim_when_delivery_returns_none(self):
        agent, service = _build_agent()
        composite_key = "session-delivery-failed:/tmp/work"
        context = SimpleNamespace(
            platform_specific={"agent_session_id": "sess-delivery-failed"}
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-delivery-failed",
            activity_id="task-690",
            kind="local_agent",
            turn_id="origin-turn",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-690",
            status="completed",
            metadata={"summary": "Background verification finished"},
            expects_output=True,
        )
        activity = service.activities.claim_completed_output("claude", composite_key)
        self.assertIsNotNone(activity)
        record = agent._retain_activity_output_record(
            composite_key, [activity], text="Full background result",
        )
        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt(None))

        should_retry = await agent._flush_detached_activity_output(composite_key, context)

        self.assertTrue(should_retry)
        self.assertIsNotNone(agent._output_record(composite_key, None, owner="activity"))
        self.assertEqual(
            record.text,
            "Full background result",
        )
        self.assertTrue(service.activities.has_claimed_output("claude", composite_key))

    async def test_detached_durable_settlement_error_retries_same_claim(self):
        agent, service = _build_agent()
        composite_key = "session-detached-durable-retry:/tmp/work"
        context = SimpleNamespace(
            platform_specific={"agent_session_id": "sess-detached-durable-retry"}
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-detached-durable-retry",
            activity_id="task-detached-durable-retry",
            kind="local_agent",
            run_id="run-detached-durable-retry",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-detached-durable-retry",
            status="completed",
            metadata={"summary": "Background verification finished"},
            expects_output=True,
        )
        activity = service.activities.claim_completed_output(
            "claude",
            composite_key,
        )
        self.assertIsNotNone(activity)
        agent._retain_activity_output_record(
            composite_key, [activity], text="Full background result",
        )
        agent._emit_activity_result = AsyncMock(
            side_effect=ActivityOutputDeliveryError(
                "durable output needs local settlement",
                delivered=True,
                durable=True,
                message_id="accepted-message",
            )
        )

        with patch.object(agent, "_schedule_completed_activity_flush") as schedule:
            should_retry = await agent._flush_detached_activity_output(composite_key, context)

        schedule.assert_called_once_with(composite_key, context)
        self.assertTrue(should_retry)
        self.assertIsNotNone(agent._output_record(composite_key, None, owner="activity"))
        self.assertTrue(service.activities.has_claimed_output("claude", composite_key))

        agent._emit_activity_result = ClaudeAgent._emit_activity_result.__get__(agent)
        agent.emit_result_message = _dispatcher_owned_emit(service)
        self.assertFalse(
            await agent._flush_detached_activity_output(composite_key, context)
        )
        self.assertIsNone(agent._output_record(composite_key, None, owner="activity"))
        self.assertFalse(service.activities.has_claimed_output("claude", composite_key))

    async def test_requeued_request_activity_restores_terminal_turn_policy(self):
        agent, service = _build_agent()
        composite_key = "session-requeued-policy:/tmp/work"
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-requeued-policy",
            activity_id="task-690",
            kind="local_agent",
            turn_id="origin-turn",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-690",
            status="completed",
            expects_output=True,
        )
        activity = service.activities.claim_completed_output("claude", composite_key)
        self.assertIsNotNone(activity)
        request = SimpleNamespace(
            output_activities=[activity],
            output=agent._activity_message_output(
                activity,
                detached=False,
                completes_turn=True,
            ),
        )

        agent._requeue_request_activity(request)

        self.assertEqual(request.output_activities, [])
        restored = terminal_output_for(request)
        self.assertTrue(restored.completes_turn)
        self.assertTrue(restored.settles_run)
        self.assertIsNone(restored.activity_id)
        self.assertIsNotNone(
            service.activities.claim_completed_output("claude", composite_key)
        )

    async def test_requeued_activity_batch_preserves_fifo_order(self):
        agent, service = _build_agent()
        composite_key = "session-requeued-batch-order:/tmp/work"
        for activity_id in ("task-build", "task-rebuild"):
            service.activities.start(
                backend="claude",
                runtime_key=composite_key,
                session_id="sess-requeued-batch-order",
                activity_id=activity_id,
                kind="local_bash",
                turn_id="origin-turn",
            )
            service.activities.complete(
                backend="claude",
                runtime_key=composite_key,
                activity_id=activity_id,
                status="completed",
                expects_output=True,
            )
        claimed = service.activities.claim_completed_output_batch(
            "claude",
            composite_key,
        )
        self.assertEqual(
            [activity.id for activity in claimed],
            ["task-build", "task-rebuild"],
        )
        request = SimpleNamespace(
            output_activities=claimed,
            output=agent._activity_message_output(
                claimed[-1],
                detached=False,
                completes_turn=True,
            ),
        )

        agent._requeue_request_activity(request)

        retried = service.activities.claim_completed_output_batch(
            "claude",
            composite_key,
        )
        self.assertEqual(
            [activity.id for activity in retried],
            ["task-build", "task-rebuild"],
        )
        self.assertEqual(service.activities.requeue_completed_outputs(retried), 2)

    async def test_pending_batch_defers_without_explicit_activity_binding(self):
        agent, service = _build_agent()
        composite_key = "session-global-requeue-order:/tmp/work"
        pending_request = SimpleNamespace(
            context=SimpleNamespace(
                platform_specific={"turn_token": "current-turn"},
            ),
            output_activities=[],
        )
        agent._pending_requests[composite_key] = [pending_request]
        context = SimpleNamespace(
            platform_specific={"agent_session_id": "sess-global-requeue-order"},
        )
        for activity_id, turn_id in (
            ("task-old", "older-turn"),
            ("task-current-a", "current-turn"),
            ("task-current-b", "current-turn"),
        ):
            service.activities.start(
                backend="claude",
                runtime_key=composite_key,
                session_id="sess-global-requeue-order",
                activity_id=activity_id,
                kind="local_bash",
                turn_id=turn_id,
            )
            service.activities.complete(
                backend="claude",
                runtime_key=composite_key,
                activity_id=activity_id,
                status="completed",
                metadata={"summary": f"{activity_id} finished"},
                expects_output=True,
            )
        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt(None))

        should_retry = await agent._flush_completed_activity_outputs(
            composite_key,
            context,
        )

        self.assertTrue(should_retry)
        agent.emit_result_message.assert_not_awaited()
        self.assertTrue(service.activities.has_completed_output("claude", composite_key))
        self.assertEqual(pending_request.output_activities, [])

    async def test_terminal_only_activity_waits_queued_until_pending_turn_finishes(self):
        agent, service = _build_agent()
        agent.ACTIVITY_OUTPUT_FLUSH_GRACE_SECONDS = 0
        composite_key = "session-retry-flush:/tmp/work"
        agent._pending_requests[composite_key] = [
            SimpleNamespace(
                context=SimpleNamespace(platform_specific={"turn_token": "newer-turn"})
            )
        ]
        context = SimpleNamespace(platform_specific={"agent_session_id": "sess-retry"})
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-retry",
            activity_id="task-690",
            kind="local_agent",
            turn_id="origin-turn",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-690",
            status="completed",
            metadata={"summary": "Background verification finished"},
            expects_output=True,
        )
        agent.emit_result_message = _dispatcher_owned_emit(service)

        should_retry = await agent._flush_completed_activity_outputs(
            composite_key,
            context,
        )

        self.assertTrue(should_retry)
        agent.emit_result_message.assert_not_awaited()
        self.assertTrue(service.activities.has_completed_output("claude", composite_key))
        agent._pending_requests.pop(composite_key)
        should_retry = await agent._flush_completed_activity_outputs(
            composite_key,
            context,
        )

        self.assertFalse(should_retry)
        agent.emit_result_message.assert_awaited_once()
        self.assertFalse(service.activities.has_completed_output("claude", composite_key))
        self.assertFalse(agent._activity_output_pending(composite_key))

    async def test_same_turn_summary_does_not_claim_pending_turn(self):
        agent, service = _build_agent()
        composite_key = "session-same-turn-retry:/tmp/work"
        pending_request = SimpleNamespace(
            context=SimpleNamespace(platform_specific={"turn_token": "origin-turn"})
        )
        agent._pending_requests[composite_key] = [pending_request]
        context = SimpleNamespace(
            platform_specific={"agent_session_id": "sess-same-turn-retry"}
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-same-turn-retry",
            activity_id="task-690",
            kind="local_agent",
            turn_id="origin-turn",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-690",
            status="completed",
            metadata={"summary": "Background verification finished"},
            expects_output=True,
        )
        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt(None))

        should_retry = await agent._flush_completed_activity_outputs(
            composite_key,
            context,
        )

        self.assertTrue(should_retry)
        self.assertTrue(agent._has_pending_requests(composite_key))
        agent.emit_result_message.assert_not_awaited()
        self.assertTrue(service.activities.has_completed_output("claude", composite_key))

    async def test_result_frame_activity_delivery_failure_retries_detached(self):
        agent, service = _build_agent()
        agent.ACTIVITY_OUTPUT_FLUSH_GRACE_SECONDS = 3600
        composite_key = "session-result-retry:/tmp/work"
        pending_context = SimpleNamespace(
            platform_specific={"turn_token": "origin-turn"},
        )
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_session_id": "sess-result-retry",
                "turn_token": "origin-turn",
            },
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-result-retry",
            activity_id="task-690",
            kind="local_agent",
            turn_id="origin-turn",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-690",
            status="completed",
            metadata={"summary": "Background verification finished"},
            expects_output=True,
        )
        activity = service.activities.claim_completed_output("claude", composite_key)
        self.assertIsNotNone(activity)
        pending_request = SimpleNamespace(
            context=pending_context,
            output_activities=[activity],
        )
        agent._pending_requests[composite_key] = [pending_request]
        emit_attempts = 0

        async def emit_result(*_args, **kwargs):
            nonlocal emit_attempts
            emit_attempts += 1
            if emit_attempts == 1:
                return DeliveryReceipt(None)
            self.assertTrue(
                service.activities.settle_completed_output_batch(
                    kwargs["output"],
                    accepted_message_exists=True,
                )
            )
            return DeliveryReceipt("delivered-message-id")

        agent.emit_result_message = AsyncMock(side_effect=emit_result)
        agent._remove_result_pending_reaction = AsyncMock()
        result_processed = asyncio.Event()
        release_receiver = asyncio.Event()

        class _Client:
            def receive_messages(self):
                async def _iterate():
                    yield ResultMessage()
                    result_processed.set()
                    await release_receiver.wait()

                return _iterate()

        receiver = asyncio.create_task(
            agent._receive_messages(
                _Client(),
                "session-result-retry",
                "/tmp/work",
                context,
                composite_key=composite_key,
            )
        )
        await asyncio.wait_for(result_processed.wait(), timeout=1)

        self.assertFalse(agent._has_pending_requests(composite_key))
        agent._remove_result_pending_reaction.assert_awaited_once_with(
            composite_key,
            context,
            pending_request,
        )
        self.assertTrue(service.activities.has_completed_output("claude", composite_key))

        release_receiver.set()
        await receiver

        self.assertFalse(agent._has_pending_requests(composite_key))
        self.assertEqual(agent.emit_result_message.await_count, 2)
        first_output = agent.emit_result_message.await_args_list[0].kwargs["output"]
        second_output = agent.emit_result_message.await_args_list[1].kwargs["output"]
        self.assertFalse(first_output.detached)
        self.assertTrue(first_output.completes_turn)
        self.assertTrue(second_output.detached)
        self.assertFalse(second_output.completes_turn)
        self.assertFalse(service.activities.has_completed_output("claude", composite_key))

    async def test_runtime_disconnect_marks_session_idle_after_activity_cleanup(self):
        mark_idle_calls: list[str] = []
        agent, service = _build_agent(mark_idle_calls=mark_idle_calls)
        composite_key = "session-disconnected:/tmp/work"
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-disconnected",
            activity_id="task-690",
            kind="local_agent",
        )

        agent._end_activity_runtime(composite_key)

        self.assertFalse(service.activities.has_active("claude", composite_key))
        self.assertEqual(mark_idle_calls, [composite_key])

    async def test_ambiguous_task_start_does_not_copy_current_request_run(self):
        agent, service = _build_agent()
        composite_key = "session-lineage:/tmp/work"
        pending_context = SimpleNamespace(
            platform_specific={
                "task_trigger_kind": "agent_run",
                "task_execution_id": "run-current",
                "turn_token": "current-turn",
            }
        )
        agent._pending_requests[composite_key] = [SimpleNamespace(context=pending_context)]
        receiver_context = SimpleNamespace(
            platform_specific={
                "task_trigger_kind": "agent_run",
                "task_execution_id": "run-stale",
                "turn_token": "stale-turn",
                "agent_session_id": "sess-lineage",
            }
        )

        self.assertTrue(
            agent._handle_activity_message(
                TaskStartedMessage(),
                composite_key,
                receiver_context,
            )
        )

        activity = service.activities.active_for_runtime("claude", composite_key)[0]
        self.assertIsNone(activity.run_id)
        self.assertIsNone(activity.turn_id)
        self.assertNotIn("run_ids", activity.metadata)
        self.assertTrue(activity.metadata["provenance_pending"])

    async def test_task_progress_keeps_ambiguous_activity_unattributed(self):
        agent, service = _build_agent()
        composite_key = "session-progress-lineage:/tmp/work"
        origin_context = SimpleNamespace(
            platform_specific={
                "task_trigger_kind": "agent_run",
                "task_execution_id": "run-origin",
                "turn_token": "turn-origin",
            }
        )
        agent._pending_requests[composite_key] = [SimpleNamespace(context=origin_context)]
        receiver_context = SimpleNamespace(
            platform_specific={"agent_session_id": "sess-progress-lineage"},
        )
        self.assertTrue(
            agent._handle_activity_message(
                TaskStartedMessage(),
                composite_key,
                receiver_context,
            )
        )

        newer_context = SimpleNamespace(
            platform_specific={
                "task_trigger_kind": "agent_run",
                "task_execution_id": "run-newer",
                "turn_token": "turn-newer",
            }
        )
        agent._pending_requests[composite_key] = [SimpleNamespace(context=newer_context)]
        progress = SimpleNamespace(
            subtype="task_progress",
            task_id="task-690",
            description="Still working",
            data={},
        )
        self.assertTrue(
            agent._handle_activity_message(
                progress,
                composite_key,
                receiver_context,
            )
        )

        activity = service.activities.active_for_runtime("claude", composite_key)[0]
        self.assertIsNone(activity.run_id)
        self.assertIsNone(activity.turn_id)
        self.assertNotIn("run_ids", activity.metadata)
        self.assertTrue(activity.metadata["provenance_pending"])

        self.assertTrue(
            agent._handle_activity_message(
                TaskNotificationMessage(),
                composite_key,
                receiver_context,
            )
        )
        completed = service.activities.claim_completed_output("claude", composite_key)
        self.assertIsNotNone(completed)
        self.assertIsNone(completed.run_id)
        self.assertIsNone(completed.turn_id)
        self.assertNotIn("run_ids", completed.metadata)
        self.assertTrue(completed.metadata["provenance_pending"])

    async def test_failed_task_does_not_claim_a_missing_followup_output(self):
        mark_idle_calls: list[str] = []
        agent, service = _build_agent(mark_idle_calls=mark_idle_calls)
        composite_key = "session-failed:/tmp/work"
        context = SimpleNamespace(
            platform_specific={"agent_session_id": "sess-failed"},
        )
        failed = TaskNotificationMessage()
        failed.status = "failed"

        self.assertTrue(agent._handle_activity_message(TaskStartedMessage(), composite_key, context))
        self.assertTrue(agent._handle_activity_message(failed, composite_key, context))

        self.assertIsNone(service.activities.claim_completed_output("claude", composite_key))
        self.assertEqual(mark_idle_calls, [composite_key])

    async def test_completed_background_task_output_does_not_settle_newer_user_turn(self):
        agent, service = _build_agent()
        composite_key = "session-690:/tmp/work"
        gate = service._get_turn_gate(composite_key)
        await gate.lock.acquire()
        gate.token = "USER-TURN"
        gate.backend = "claude"
        gate.runtime_started = True
        user_context = SimpleNamespace(
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_runtime_turn_token": "USER-TURN",
                "turn_token": "user-turn",
            }
        )
        user_request = SimpleNamespace(context=user_context)
        agent._pending_requests[composite_key] = [user_request]
        agent._pending_assistant_message[composite_key] = "newer turn draft"
        receiver_context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_runtime_turn_token": "OLD-TURN",
                "turn_token": "old-turn",
                "agent_session_id": "sess-690",
            },
        )
        agent.emit_result_message = _dispatcher_owned_emit(service)
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-690",
            activity_id="task-690",
            kind="local_agent",
            parent_activity_id="tool-690",
            turn_id="origin-turn",
        )

        await agent._receive_messages(
            _task_notification_then_result_client(),
            "session-690",
            "/tmp/work",
            receiver_context,
            composite_key=composite_key,
        )

        agent.emit_result_message.assert_awaited_once()
        output = agent.emit_result_message.await_args.kwargs["output"]
        self.assertTrue(output.detached)
        self.assertFalse(output.completes_turn)
        self.assertTrue(output.completes_run)
        self.assertEqual(output.activity_id, "task-690")
        self.assertEqual(output.causation_id, "tool-690")
        self.assertEqual(output.provenance(receiver_context)["turn_id"], "origin-turn")
        self.assertEqual(agent._pending_requests[composite_key], [user_request])
        self.assertEqual(agent._pending_assistant_message[composite_key], "newer turn draft")
        # Hard #862 invariant: background delivery cannot settle a newer Turn.
        self.assertEqual(gate.token, "USER-TURN")
        self.assertTrue(gate.lock.locked())
        agent.controller.emit_agent_message.assert_not_awaited()

    async def test_title_backfill_failure_does_not_requeue_delivered_activity(self):
        agent, service = _build_agent()
        composite_key = "session-title-backfill:/tmp/work"
        pending_context = SimpleNamespace(
            platform_specific={"turn_token": "origin-turn"},
        )
        pending_request = SimpleNamespace(context=pending_context)
        agent._pending_requests[composite_key] = [pending_request]
        receiver_context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_session_id": "sess-title-backfill",
                "turn_token": "origin-turn",
            },
        )
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-title-backfill",
            activity_id="task-690",
            kind="local_agent",
            turn_id="origin-turn",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-690",
            status="completed",
            metadata={"summary": "Background verification finished"},
            expects_output=True,
        )
        agent.emit_result_message = _dispatcher_owned_emit(service)
        agent._native_session_ids[composite_key] = "claude-native-session"
        agent._maybe_backfill_session_title = Mock(
            side_effect=RuntimeError("title store unavailable")
        )

        await agent._receive_messages(
            _one_result_client(),
            "session-title-backfill",
            "/tmp/work",
            receiver_context,
            composite_key=composite_key,
        )

        self.assertEqual(agent.emit_result_message.await_count, 2)
        agent._maybe_backfill_session_title.assert_called_once_with(
            pending_request,
            "claude-native-session",
        )
        self.assertFalse(service.activities.has_completed_output("claude", composite_key))
        self.assertIsNone(
            service.activities.claim_completed_output("claude", composite_key)
        )

    async def test_contended_activity_result_does_not_poison_next_user_result(self):
        agent, service = _build_agent()
        composite_key = "session-contended:/tmp/work"
        gate = service._get_turn_gate(composite_key)
        await gate.lock.acquire()
        gate.token = "USER-TURN"
        gate.backend = "claude"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_runtime_turn_token": "OLD-TURN",
                "turn_token": "old-turn",
                "agent_session_id": "sess-contended",
            },
        )
        agent.emit_result_message = _dispatcher_owned_emit(service)
        service.activities.start(
            backend="claude",
            runtime_key=composite_key,
            session_id="sess-contended",
            activity_id="task-690",
            kind="local_agent",
            turn_id="origin-turn",
        )
        service.activities.complete(
            backend="claude",
            runtime_key=composite_key,
            activity_id="task-690",
            status="completed",
            metadata={"summary": "Background verification finished"},
            expects_output=True,
        )

        mode = await agent._maybe_begin_agent_initiated_turn(
            context,
            composite_key,
            "session-contended",
            "/tmp/work",
            "session-key",
            message_type="result",
        )

        self.assertEqual(mode, "activity")
        agent.emit_result_message.assert_not_awaited()
        self.assertIsNotNone(agent._output_record(composite_key, None, owner="activity"))
        self.assertEqual(gate.token, "USER-TURN")

        await agent._receive_messages(
            _one_result_client(),
            "session-contended",
            "/tmp/work",
            context,
            composite_key=composite_key,
        )

        first_call = agent.emit_result_message.await_args
        activity_output = first_call.kwargs["output"]
        self.assertTrue(activity_output.detached)
        self.assertFalse(activity_output.completes_turn)
        self.assertIsNone(agent._output_record(composite_key, None, owner="activity"))
        self.assertEqual(gate.token, "USER-TURN")

        user_request = SimpleNamespace(
            context=SimpleNamespace(
                platform_specific={
                    "agent_runtime_turn_key": composite_key,
                    "agent_runtime_turn_token": "USER-TURN",
                    "turn_token": "user-turn",
                }
            )
        )
        agent._pending_requests[composite_key] = [user_request]
        await agent._receive_messages(
            _one_result_client(),
            "session-contended",
            "/tmp/work",
            context,
            composite_key=composite_key,
        )

        self.assertEqual(agent.emit_result_message.await_count, 2)
        user_result_call = agent.emit_result_message.await_args
        self.assertIs(user_result_call.kwargs["request"], user_request)
        self.assertNotIn("output", user_result_call.kwargs)
        self.assertFalse(agent._has_pending_requests(composite_key))
        gate.lock.release()

    async def test_contended_schedule_wakeup_result_is_delivered_detached(self):
        agent, service = _build_agent()
        composite_key = "session-wakeup:/tmp/work"
        gate = service._get_turn_gate(composite_key)
        await gate.lock.acquire()
        gate.token = "USER-TURN"
        gate.backend = "claude"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_runtime_turn_token": "OLD-TURN",
                "agent_session_id": "sess-wakeup",
            },
        )
        agent.emit_result_message = _dispatcher_owned_emit(service)
        try:
            await agent._receive_messages(
                _one_result_client(),
                "session-wakeup",
                "/tmp/work",
                context,
                composite_key=composite_key,
            )
        finally:
            gate.lock.release()

        agent.emit_result_message.assert_awaited_once()
        output = agent.emit_result_message.await_args.kwargs["output"]
        self.assertTrue(output.detached)
        self.assertFalse(output.completes_turn)
        self.assertFalse(output.completes_run)
        self.assertEqual(gate.token, "USER-TURN")
        self.assertFalse(agent._has_pending_requests(composite_key))

    async def test_identical_schedule_wakeup_results_get_distinct_output_ids(self):
        agent, service = _build_agent()
        composite_key = "session-repeat-wakeup:/tmp/work"
        gate = service._get_turn_gate(composite_key)
        await gate.lock.acquire()
        gate.token = "USER-TURN"
        gate.backend = "claude"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_runtime_turn_token": "OLD-TURN",
                "agent_session_id": "sess-repeat-wakeup",
            },
        )
        agent.emit_result_message = AsyncMock()
        try:
            await agent._receive_messages(
                _two_result_client(),
                "session-repeat-wakeup",
                "/tmp/work",
                context,
                composite_key=composite_key,
            )
        finally:
            gate.lock.release()

        self.assertEqual(agent.emit_result_message.await_count, 2)
        output_ids = [
            call.kwargs["output"].idempotency_key
            for call in agent.emit_result_message.await_args_list
        ]
        self.assertEqual(len(set(output_ids)), 2)

    async def test_task_completion_is_detached_from_human_result(self):
        agent, service = _build_agent()
        composite_key = "session-current:/tmp/work"
        gate = service._get_turn_gate(composite_key)
        await gate.lock.acquire()
        gate.token = "CURRENT-TURN"
        gate.backend = "claude"
        user_context = SimpleNamespace(
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_runtime_turn_token": "CURRENT-TURN",
                "turn_token": "current-turn",
            }
        )
        pending_request = SimpleNamespace(context=user_context)
        agent._pending_requests[composite_key] = [pending_request]
        receiver_context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_runtime_turn_token": "CURRENT-TURN",
                "turn_token": "current-turn",
                "agent_session_id": "sess-current",
            },
        )
        agent.emit_result_message = AsyncMock()

        await agent._receive_messages(
            _completed_task_then_result_client(),
            "session-current",
            "/tmp/work",
            receiver_context,
            composite_key=composite_key,
        )

        # The current master contract deliberately treats the SDK Task summary
        # as a non-visible receipt.  With no Assistant text, the detached
        # Activity settles through the controller's silent result path rather
        # than ``emit_result_message``.
        self.assertEqual(agent.emit_result_message.await_count, 1)
        human_call = agent.emit_result_message.await_args
        self.assertIs(human_call.kwargs["request"], pending_request)
        self.assertNotIn("output", human_call.kwargs)
        detached_call = agent.controller.emit_agent_message.await_args
        detached_output = detached_call.kwargs["output"]
        self.assertTrue(detached_output.detached)
        self.assertFalse(detached_output.completes_turn)
        self.assertEqual(detached_output.activity_id, "task-690")
        self.assertFalse(agent._has_pending_requests(composite_key))

    async def test_non_actionable_fallback_does_not_open_agent_initiated_turn(self):
        active_calls: list[str] = []
        agent, service = _build_agent(active_calls=active_calls)
        composite_key = "session-fallback:/tmp/work"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_runtime_turn_token": "OLD",
                "agent_session_id": "sess-fallback",
            },
        )

        await agent._receive_messages(
            _fallback_client(
                {
                    "direction": "declined",
                    "original_model": "claude-fable-5",
                    "fallback_model": "claude-opus-4-8",
                }
            ),
            "session-fallback",
            "/tmp/work",
            context,
            composite_key=composite_key,
        )

        gate = service._get_turn_gate(composite_key)
        self.assertFalse(gate.lock.locked())
        self.assertEqual(gate.token, "")
        self.assertFalse(agent._has_pending_requests(composite_key))
        self.assertEqual(active_calls, [])
        agent.controller.emit_agent_message.assert_not_awaited()

    async def test_fallback_notice_is_dropped_when_agent_initiated_turn_is_contended(self):
        agent, service = _build_agent()
        composite_key = "session-fallback:/tmp/work"
        gate = service._get_turn_gate(composite_key)
        await gate.lock.acquire()
        gate.token = "USER-TURN"
        gate.backend = "claude"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_runtime_turn_token": "OLD",
                "agent_session_id": "sess-fallback",
            },
        )
        try:
            await agent._receive_messages(
                _fallback_client(
                    {
                        "originalModel": "claude-fable-5",
                        "fallbackModel": "claude-opus-4-8",
                    }
                ),
                "session-fallback",
                "/tmp/work",
                context,
                composite_key=composite_key,
            )
        finally:
            gate.lock.release()

        self.assertEqual(gate.token, "USER-TURN")
        self.assertFalse(agent._has_pending_requests(composite_key))
        agent.controller.emit_agent_message.assert_not_awaited()

    async def test_unsolicited_reply_is_delivered_not_dropped(self):
        running_calls: list = []
        mark_idle_calls: list[str] = []
        active_calls: list[str] = []
        agent, service = _build_agent(
            running_calls=running_calls, mark_idle_calls=mark_idle_calls, active_calls=active_calls
        )
        composite_key = "session-1:/tmp/work"
        # Receiver context as it looks AFTER the previous turn completed: a stale
        # runtime-turn token, no pending request, and the gate already released.
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_runtime_turn_token": "OLD",
                "agent_session_id": "sess-1",
            },
        )
        self.assertFalse(service.emit_matches_runtime_turn(context))

        # Capture whether the guard would pass at the moment the result is emitted.
        guard_at_emit: list[bool] = []
        token_at_emit: list[str] = []

        async def _capture_result(ctx, *a, **k):
            guard_at_emit.append(service.emit_matches_runtime_turn(ctx))
            token_at_emit.append(service._get_turn_gate(composite_key).token)
            service.release_runtime_turn(ctx)

        agent.emit_result_message = AsyncMock(side_effect=_capture_result)

        await agent._receive_messages(
            _assistant_then_result_client(),
            "session-1",
            "/tmp/work",
            context,
            composite_key=composite_key,
        )

        # The reply reached emit (was NOT dropped), and the guard passed.
        agent.emit_result_message.assert_awaited_once()
        self.assertEqual(guard_at_emit, [True])
        # A real agent-initiated turn was opened (fresh token, not the stale one).
        gate = service._get_turn_gate(composite_key)
        self.assertNotEqual(token_at_emit, ["OLD"])
        self.assertTrue(token_at_emit[0])
        self.assertEqual(gate.token, "")
        # INBOUND chokepoint fired once and the turn settled (synthetic request popped).
        self.assertEqual(len(running_calls), 1)
        # Marked active on open (eviction parity with a user turn) then idle on settle.
        self.assertEqual(active_calls, [composite_key])
        self.assertEqual(mark_idle_calls, [composite_key])
        self.assertFalse(agent._has_pending_requests(composite_key))

    async def test_normal_turn_with_pending_request_does_not_reopen(self):
        agent, service = _build_agent()
        composite_key = "session-2:/tmp/work"
        gate = service._get_turn_gate(composite_key)
        await gate.lock.acquire()
        gate.token = "R1"
        gate.backend = "claude"
        context = SimpleNamespace(
            user_id="U1",
            channel_id="C1",
            platform="avibe",
            platform_specific={
                "agent_runtime_turn_key": composite_key,
                "agent_runtime_turn_token": "R1",
                "agent_session_id": "sess-2",
            },
        )
        # A real turn is in flight: one pending request already enqueued.
        agent._pending_requests[composite_key] = [SimpleNamespace(context=context)]
        agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt(None))

        await agent._receive_messages(
            _one_result_client(),
            "session-2",
            "/tmp/work",
            context,
            composite_key=composite_key,
        )

        agent.emit_result_message.assert_awaited_once()
        # The gate token was NOT replaced by a fresh agent-initiated token: the
        # detection correctly no-ops when a real turn already owns the session.
        self.assertEqual(gate.token, "R1")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


class ActivityRunAttributionTests(unittest.IsolatedAsyncioTestCase):
    """HFR-044 (re-validates HFR-031 / HFR-032): the fifth trigger-kind gate.

    A background Activity started inside a Harness turn must carry that turn's
    run ids. Those ids are the ONLY route by which a later recovered-Activity
    completion can find its run — its own context carries a synthetic
    ``activity:<backend>:<id>`` execution id, not a run id.
    """

    @staticmethod
    def _pending(**platform_specific):
        return SimpleNamespace(
            context=SimpleNamespace(platform_specific=dict(platform_specific))
        )

    async def test_scheduled_turn_attributes_its_activity_to_its_run(self):
        """HFR-044: a Harness turn attributes its background Activity to that turn's Run."""

        agent, _service = _build_agent()
        composite_key = "session-scheduled-activity:/tmp/work"
        agent._pending_requests[composite_key] = [
            self._pending(
                task_trigger_kind="scheduled",
                task_execution_id="run-scheduled",
                accepted_agent_run_ids=["run-scheduled", "run-coalesced"],
            )
        ]

        run_ids = agent._activity_run_ids(
            composite_key,
            SimpleNamespace(platform_specific={}),
        )

        self.assertEqual(run_ids, ["run-scheduled", "run-coalesced"])

    async def test_watch_turn_attributes_its_activity_to_its_run(self):
        agent, _service = _build_agent()
        composite_key = "session-watch-activity:/tmp/work"
        agent._pending_requests[composite_key] = [
            self._pending(task_trigger_kind="watch", task_execution_id="run-watch")
        ]

        run_ids = agent._activity_run_ids(
            composite_key,
            SimpleNamespace(platform_specific={}),
        )

        self.assertEqual(run_ids, ["run-watch"])

    async def test_recovered_activity_execution_id_is_not_read_as_a_run_id(self):
        """``activity_recovery`` is excluded on purpose: its execution id is a
        synthetic Activity id, so attributing it as a run id would address every
        later write to a row that cannot exist."""
        agent, _service = _build_agent()
        composite_key = "session-activity-recovery:/tmp/work"
        agent._pending_requests[composite_key] = [
            self._pending(
                task_trigger_kind="activity_recovery",
                task_execution_id="activity:claude:act-1",
            )
        ]

        run_ids = agent._activity_run_ids(
            composite_key,
            SimpleNamespace(platform_specific={}),
        )

        self.assertEqual(run_ids, [])

    async def test_ordinary_user_turn_attributes_no_run(self):
        agent, _service = _build_agent()
        composite_key = "session-user-turn:/tmp/work"
        agent._pending_requests[composite_key] = [
            self._pending(task_execution_id="not-a-run")
        ]

        run_ids = agent._activity_run_ids(
            composite_key,
            SimpleNamespace(platform_specific={}),
        )

        self.assertEqual(run_ids, [])
