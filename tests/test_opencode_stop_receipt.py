"""OpenCode's /stop must leave a ⏹️ receipt like the other two backends.

After a native interrupt succeeds, Stop cancels the request that owns the 👀.
That coroutine cannot tell a user stop from a shutdown or a ``clear_sessions``
sweep on its own, so ``handle_stop`` publishes the intent for the duration of
the cancellation. Without it, an OpenCode stop clears the reaction and emits a
silent result — a turn that ends with no trace at all.
"""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.v2_sessions import ActivePollInfo
from core.native_dispatch_phase import mark_prewrite_user_stop
from core.processing_indicator import STOPPED_REACTION_EMOJI, ProcessingIndicatorService
from core.services.agent_steering import ActiveSteerTarget
from modules.agents.base import AgentRequest
from modules.agents.opencode.agent import OpenCodeAgent
from modules.agents.opencode.poll_loop import OpenCodePollLoop
from modules.agents.opencode.session import OpenCodeSessionManager
from modules.agents.opencode.v2_client import PROTOCOL_V1, PROTOCOL_V2
from modules.im.base import MessageContext
from tests.opencode_generation_fakes import serve_opencode_agent


def _agent():
    agent = object.__new__(OpenCodeAgent)
    agent._active_requests = {}
    agent._user_stopped_sessions = set()
    agent._session_generations = {}
    session_lock = asyncio.Lock()
    agent._session_manager = SimpleNamespace(
        get_request_session=lambda _base: None,
        get_session_lock=lambda _base: session_lock,
    )

    agent._steering_states = {}
    agent._abort_active_request = AsyncMock(wraps=agent._abort_active_request)
    agent.sessions = SimpleNamespace(remove_active_poll=Mock())
    agent.controller = SimpleNamespace(emit_agent_message=AsyncMock())
    return agent


def _request(session_id="session-1"):
    return SimpleNamespace(
        base_session_id=session_id,
        working_path="/tmp",
        context=SimpleNamespace(platform_specific={}),
        output=None,
    )


class OpenCodeStopIntentTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_abort_settles_before_request_releases_turn_ownership(self):
        agent = _agent()
        request = _request()
        request_started = asyncio.Event()
        abort_started = asyncio.Event()
        release_abort = asyncio.Event()
        agent.controller.mark_turn_complete = Mock()

        async def in_flight(_request):
            request_started.set()
            await asyncio.Event().wait()

        async def abort(_session_id, _directory):
            abort_started.set()
            await release_abort.wait()
            return True

        agent._process_message = in_flight
        agent._session_generations["session-1"] = SimpleNamespace(abort_session=abort)
        agent._session_manager.get_request_session = lambda _base: ("sid", "/tmp", "key")
        agent.sessions.get_active_poll = Mock(return_value=None)
        agent._session_manager.pop_request_session = Mock()

        message_task = asyncio.create_task(agent.handle_message(request))
        await request_started.wait()
        stop_task = asyncio.create_task(agent.handle_stop(request))
        await abort_started.wait()
        await asyncio.sleep(0)

        self.assertFalse(message_task.done())
        self.assertFalse(agent._active_requests["session-1"].cancelling())
        self.assertEqual(agent._user_stopped_sessions, set())
        agent.controller.mark_turn_complete.assert_not_called()

        release_abort.set()
        self.assertTrue(await stop_task)
        await message_task

        agent.controller.mark_turn_complete.assert_called_once_with(request.context, settled_by="stopped")

    async def test_cancelled_request_sees_the_user_stop_intent(self):
        agent = _agent()
        observed: list[bool] = []
        entered = asyncio.Event()

        async def in_flight():
            try:
                entered.set()
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                # This is the branch that decides between a plain removal and
                # the receipt; it must be able to see the intent from here.
                observed.append("session-1" in agent._user_stopped_sessions)
                raise

        task = asyncio.create_task(in_flight())
        agent._active_requests["session-1"] = task
        await entered.wait()

        result = await agent.handle_stop(_request())

        self.assertTrue(result)
        self.assertEqual(observed, [True])
        # Cleared afterwards: a later shutdown of the same session is not a stop.
        self.assertEqual(agent._user_stopped_sessions, set())

    async def test_result_that_wins_during_abort_is_authoritative(self):
        agent = _agent()
        release_result = asyncio.Event()

        async def abort(_session_id, _directory):
            release_result.set()
            await task
            return True

        task = asyncio.create_task(release_result.wait())
        agent._active_requests["session-1"] = task
        agent._session_manager.get_request_session = lambda _base: ("sid", "/tmp", "key")
        agent._session_generations["session-1"] = SimpleNamespace(abort_session=abort)
        self.assertFalse(await agent.handle_stop(_request()))
        self.assertTrue(task.result())
        agent.controller.emit_agent_message.assert_not_awaited()
        self.assertEqual(agent._user_stopped_sessions, set())

    async def test_the_intent_is_claimed_once(self):
        # The request coroutine may encounter nested cancellation cleanup, but
        # only its first claim may stamp the terminal receipt.
        agent = _agent()
        agent._user_stopped_sessions.add("session-1")

        self.assertTrue(agent.consume_user_stop_intent("session-1"))
        self.assertFalse(agent.consume_user_stop_intent("session-1"))
        self.assertFalse(agent.consume_user_stop_intent(""))

    async def test_stop_of_an_idle_session_publishes_no_intent(self):
        agent = _agent()

        result = await agent.handle_stop(_request())

        self.assertFalse(result)
        agent._abort_active_request.assert_not_awaited()
        self.assertEqual(agent._user_stopped_sessions, set())

    async def test_prestart_cancellation_stamps_stop_receipt(self):
        agent = _agent()
        request = _request()
        agent._remove_ack_reaction = AsyncMock()
        mark_prewrite_user_stop(request.context)

        await agent._finish_prestart_cancellation(request)

        agent._remove_ack_reaction.assert_awaited_once_with(
            request,
            terminal_emoji=STOPPED_REACTION_EMOJI,
        )
        self.assertEqual(agent._user_stopped_sessions, set())

    async def test_restored_poll_cancellation_stamps_its_retained_request(self):
        entered = asyncio.Event()
        cleanups: list[tuple[object, object]] = []

        class _Controller:
            def __init__(self):
                self.config = SimpleNamespace(
                    platform="slack",
                    ack_mode="reaction",
                    language="en",
                )
                self.processing_indicator = ProcessingIndicatorService(self)

            async def emit_agent_message(self, *_args, **_kwargs):
                return None

        class _Server:
            async def list_messages(self, _session_id: str = "", _directory: str = "", **_kwargs):
                entered.set()
                await asyncio.Event().wait()

        agent = SimpleNamespace(
            controller=_Controller(),
            opencode_config=SimpleNamespace(),
            sessions=SimpleNamespace(remove_active_poll=Mock()),
            _user_stopped_sessions={"session-1"},
        )

        async def _remove_ack_reaction(request, *, terminal_emoji=None):
            cleanups.append((request, terminal_emoji))

        def _consume(session_id):
            return OpenCodeAgent.consume_user_stop_intent(agent, session_id)

        agent._remove_ack_reaction = _remove_ack_reaction
        agent.consume_user_stop_intent = _consume
        poll = ActivePollInfo(
            opencode_session_id="oc-1",
            base_session_id="session-1",
            channel_id="c1",
            thread_id="t1",
            settings_key="c1",
            working_path="/tmp/work",
            processing_indicator={
                "platform": "slack",
                "user_id": "u1",
                "channel_id": "c1",
                "message_id": "m1",
            },
        )
        task = asyncio.create_task(OpenCodePollLoop(agent).run_restored_poll_loop(poll, _Server()))
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        self.assertEqual(len(cleanups), 1)
        self.assertEqual(cleanups[0][0].base_session_id, poll.base_session_id)
        self.assertEqual(cleanups[0][0].terminal_reaction_message_id, "m1")
        self.assertEqual(cleanups[0][1], STOPPED_REACTION_EMOJI)
        self.assertEqual(agent._user_stopped_sessions, set())


class _StubOpenCodeServer:
    def __init__(self, *, block_start: bool = False):
        self.block_start = block_start
        self.start_entered = asyncio.Event()
        self.aborted: list[tuple[str, str]] = []

    async def ensure_directory_ready(self, _directory):
        return None

    async def list_messages(self, _session_id: str = "", _directory: str = "", **_kwargs):
        return []

    async def prompt_async(self, **_kwargs):
        return None

    async def mark_run_active(self, _session_id):
        return None

    async def mark_run_inactive(self, _session_id):
        return None

    async def abort_session(self, session_id, directory):
        self.aborted.append((session_id, directory))
        return True

    def get_default_agent_from_config(self):
        return None

    def get_agent_reasoning_effort_from_config(self, _agent):
        return None


class _BlockingPollLoop:
    def __init__(self):
        self.entered = asyncio.Event()

    async def run_prompt_poll(self, *_args, **_kwargs):
        self.entered.set()
        await asyncio.Event().wait()


class _StubSessionManager(OpenCodeSessionManager):
    async def ensure_working_dir(self, _path):
        return None

    async def get_or_create_session_id(self, _request, _server):
        return "oc-session"


def _process_message_agent(server, poll_loop=None):
    """An OpenCode agent whose real ``handle_message``/``handle_stop`` pair
    drives the real ``_process_message`` against a stub server."""

    polls: dict[str, object] = {}
    sessions = SimpleNamespace(
        add_active_poll=lambda **kwargs: polls.__setitem__(kwargs["opencode_session_id"], kwargs),
        remove_active_poll=lambda session_id: polls.pop(session_id, None),
        get_active_poll=polls.get,
        get_all_active_polls=lambda: dict(polls),
    )
    agent = OpenCodeAgent.__new__(OpenCodeAgent)
    agent.controller = SimpleNamespace(
        config=SimpleNamespace(platform="slack", reply_enhancements=False, remote_access=None, language="en"),
        processing_indicator=SimpleNamespace(snapshot_request=lambda _request: {}),
        get_opencode_overrides=lambda _context: (None, None, None),
        emit_agent_message=AsyncMock(),
    )
    agent.config = agent.controller.config
    agent.sessions = sessions
    agent.opencode_config = SimpleNamespace()
    agent._session_manager = _StubSessionManager(None, "opencode")
    agent._poll_loop = poll_loop or _BlockingPollLoop()
    agent._active_requests = {}
    agent._user_stopped_sessions = set()
    agent._delete_ack = AsyncMock()
    agent._remove_ack_reaction = AsyncMock()

    runtime = serve_opencode_agent(agent, server)
    if server.block_start:
        # The generation this turn needs is still starting.
        async def _starting(_spec):
            server.start_entered.set()
            await asyncio.Event().wait()

        runtime.acquire = _starting
    return agent


def _process_message_request():
    return AgentRequest(
        context=MessageContext(
            user_id="u",
            channel_id="c",
            platform="slack",
            platform_specific={"agent_session_id": "ses_test", "turn_token": "turn-test"},
        ),
        message="hello",
        user_message="hello",
        working_path="/tmp/work",
        base_session_id="base",
        composite_session_id="base:/tmp/work",
        session_key="slack::c",
        vibe_agent_model="fixture-provider/fixture-model",
    )


class OpenCodeProcessMessageStopReceiptTests(unittest.IsolatedAsyncioTestCase):
    """A /stop must reach the request coroutine's own cancellation branch.

    ``handle_stop`` only publishes the intent; ``_process_message`` owns the 👀
    and is the only place that trades it for the ⏹️ receipt, whether the stop
    lands before the server has started or while the poll loop is running.
    """

    async def _stop_while(self, agent, server, entered: asyncio.Event):
        request = _process_message_request()
        message_task = asyncio.create_task(agent.handle_message(request))
        await asyncio.wait(
            {message_task, asyncio.create_task(entered.wait())},
            timeout=5,
            return_when=asyncio.FIRST_COMPLETED,
        )
        self.assertTrue(entered.is_set(), "the request never reached the stop point")

        self.assertTrue(await agent.handle_stop(_process_message_request()))
        await message_task
        return request

    async def test_failed_native_stop_preserves_the_running_owner_for_retry(self):
        # The previous cancellation mock bypassed the native response and hid
        # both premature poll retirement and loss of the steering identity.
        for protocol in (PROTOCOL_V1, PROTOCOL_V2):
            with self.subTest(protocol=protocol):
                server = _StubOpenCodeServer()
                server.protocol = protocol
                server.abort_session = AsyncMock(side_effect=[False, OSError("disconnected"), True])
                agent = _process_message_agent(server)
                request = _process_message_request()
                message = asyncio.create_task(agent.handle_message(request))
                await asyncio.wait_for(agent._poll_loop.entered.wait(), timeout=5)
                owner = agent._active_requests["base"]
                target = ActiveSteerTarget(
                    runtime_key="base", logical_turn_id="turn-test",
                    context=request.context, agent_request=request, agent=agent,
                )
                identity = agent.steering_native_turn_id(target)
                self.assertIsNotNone(identity)
                for _ in range(2):
                    stop = _process_message_request()
                    self.assertFalse(await agent.handle_stop(stop))
                    self.assertEqual(stop.stop_failure_reason, "refused")
                    self.assertFalse(owner.done())
                    self.assertEqual(agent.steering_native_turn_id(target), identity)
                    self.assertIsNotNone(agent.sessions.get_active_poll("oc-session"))
                    self.assertTrue(agent._runtime.has_bound_work())
                    self.assertEqual(agent._user_stopped_sessions, set())
                    agent._remove_ack_reaction.assert_not_awaited()
                    agent.controller.emit_agent_message.assert_not_awaited()

                self.assertTrue(await agent.handle_stop(_process_message_request()))
                await message
                self.assertTrue(owner.cancelled())
                self.assertEqual(server.abort_session.await_count, 3)
                self.assertEqual(agent.sessions.get_all_active_polls(), {})
                agent._remove_ack_reaction.assert_awaited_once_with(request, terminal_emoji=STOPPED_REACTION_EMOJI)
                agent.controller.emit_agent_message.assert_awaited_once()

    async def test_v2_poll_lookup_failure_does_not_block_native_interrupt(self):
        server = _StubOpenCodeServer()
        server.protocol = PROTOCOL_V2
        agent = _process_message_agent(server)
        agent.sessions.get_active_poll = Mock(side_effect=OSError("poll unavailable"))
        await self._stop_while(agent, server, agent._poll_loop.entered)
        self.assertEqual(server.aborted, [("oc-session", "/tmp/work")])
        self.assertEqual(agent.sessions.get_all_active_polls(), {})

    async def test_stop_cannot_interrupt_delivery_of_the_natural_result(self):
        server = _StubOpenCodeServer()
        agent = _process_message_agent(server)
        agent._poll_loop.run_prompt_poll = AsyncMock(return_value=("finished", True))
        agent._maybe_backfill_session_title = Mock()
        delivering, released = asyncio.Event(), asyncio.Event()
        retiring, retired = asyncio.Event(), asyncio.Event()

        async def retire(_session_id):
            if released.is_set():
                retiring.set()
                await retired.wait()

        server.mark_run_inactive = retire

        async def deliver(_context, text, **_kwargs):
            self.assertEqual(text, "finished")
            delivering.set()
            await released.wait()

        agent.emit_result_message = AsyncMock(side_effect=deliver)
        message = asyncio.create_task(agent.handle_message(_process_message_request()))
        await asyncio.wait_for(delivering.wait(), timeout=5)
        try:
            self.assertFalse(await agent.handle_stop(_process_message_request()))
            released.set()
            await asyncio.wait_for(retiring.wait(), timeout=5)
            self.assertFalse(await agent.handle_stop(_process_message_request()))
        finally:
            released.set()
            retired.set()
            await message

        agent.emit_result_message.assert_awaited_once()
        agent.controller.emit_agent_message.assert_not_awaited()
        agent._remove_ack_reaction.assert_not_awaited()
        self.assertEqual(server.aborted, [])

    async def test_stop_during_the_poll_loop_leaves_the_stopped_receipt(self):
        server = _StubOpenCodeServer()
        poll_loop = _BlockingPollLoop()
        agent = _process_message_agent(server, poll_loop)

        request = await self._stop_while(agent, server, poll_loop.entered)

        agent._remove_ack_reaction.assert_awaited_once_with(
            request,
            terminal_emoji=STOPPED_REACTION_EMOJI,
        )
        self.assertEqual(server.aborted, [("oc-session", "/tmp/work")])
        self.assertEqual(agent.sessions.get_all_active_polls(), {})
        self.assertEqual(agent._user_stopped_sessions, set())
        # The stopped turn no longer pins its generation.
        await asyncio.gather(*agent._lifecycle_tasks)
        self.assertEqual([binding.released for binding in agent._runtime.bindings], [True])

    async def test_stop_before_the_server_starts_leaves_the_stopped_receipt(self):
        server = _StubOpenCodeServer(block_start=True)
        agent = _process_message_agent(server)

        request = await self._stop_while(agent, server, server.start_entered)

        agent._remove_ack_reaction.assert_awaited_once_with(
            request,
            terminal_emoji=STOPPED_REACTION_EMOJI,
        )
        self.assertEqual(server.aborted, [])
        self.assertEqual(agent._user_stopped_sessions, set())


if __name__ == "__main__":
    unittest.main()
