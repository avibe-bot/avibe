from __future__ import annotations

import asyncio
import json
import threading
import time
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.controller import Controller
from core.git_binary import ResolvedGit
from core.inbox_events import InboxEventBus
from core.message_output import MessageOutput
from core.session_turns import SessionTurnManager
from core.show_git import ShowGitCheckpointService
from modules.im import MessageContext


def test_dispatch_to_controller_loop_runs_callback_on_controller_loop():
    controller = Controller.__new__(Controller)
    loop = asyncio.new_event_loop()
    controller._loop = loop
    result: dict[str, object] = {}

    async def callback(value: str) -> str:
        result["thread"] = threading.current_thread().name
        result["loop"] = asyncio.get_running_loop()
        result["value"] = value
        return value.upper()

    wrapped = Controller._dispatch_to_controller_loop(controller, callback)

    def _loop_runner() -> None:
        asyncio.set_event_loop(loop)
        loop.run_forever()

    loop_thread = threading.Thread(target=_loop_runner, name="controller-loop", daemon=True)
    loop_thread.start()

    async def _invoke() -> str:
        return await wrapped("hello")

    try:
        output = asyncio.run(_invoke())
    finally:
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=2)
        loop.close()

    assert output == "HELLO"
    assert result["thread"] == "controller-loop"
    assert result["value"] == "hello"


def test_dispatch_im_message_to_controller_loop_backgrounds_untracked_platforms():
    controller = Controller.__new__(Controller)
    loop = asyncio.new_event_loop()
    controller._loop = loop
    callback_started = threading.Event()
    callback_can_finish = threading.Event()
    result: dict[str, object] = {}

    async def callback(context, value: str) -> None:
        result["thread"] = threading.current_thread().name
        result["loop"] = asyncio.get_running_loop()
        result["platform"] = context.platform
        result["value"] = value
        callback_started.set()
        await asyncio.to_thread(callback_can_finish.wait)
        result["finished"] = True

    wrapped = Controller._dispatch_im_message_to_controller_loop(controller, callback)
    context = MessageContext("U1", "C1", "slack", "10", platform_specific={"platform": "slack", "control_text": "please stop"})

    def _loop_runner() -> None:
        asyncio.set_event_loop(loop)
        loop.run_forever()

    loop_thread = threading.Thread(target=_loop_runner, name="controller-loop", daemon=True)
    loop_thread.start()

    async def _invoke() -> None:
        await asyncio.wait_for(wrapped(context, "hello"), timeout=0.2)  # A sentence with the word in it is no Stop.

    try:
        asyncio.run(_invoke())
        assert callback_started.wait(timeout=1)
        assert "finished" not in result
        callback_can_finish.set()
        deadline = loop.time() + 2
        while "finished" not in result and loop.time() < deadline:
            threading.Event().wait(0.01)
    finally:
        callback_can_finish.set()
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=2)
        loop.close()

    assert result["finished"] is True
    assert result["thread"] == "controller-loop"
    assert result["platform"] == "slack"
    assert result["value"] == "hello"


def test_dispatch_im_message_to_controller_loop_waits_for_tracked_platforms():
    controller = Controller.__new__(Controller)
    loop = asyncio.new_event_loop()
    controller._loop = loop
    callback_started = threading.Event()
    callback_can_finish = threading.Event()
    result: dict[str, object] = {}

    async def callback(context, value: str) -> str:
        result["thread"] = threading.current_thread().name
        result["loop"] = asyncio.get_running_loop()
        result["platform"] = context.platform
        result["value"] = value
        callback_started.set()
        await asyncio.to_thread(callback_can_finish.wait)
        result["finished"] = True
        return "done"

    wrapped = Controller._dispatch_im_message_to_controller_loop(controller, callback)
    context = SimpleNamespace(platform="telegram", platform_specific={"platform": "telegram"})

    def _loop_runner() -> None:
        asyncio.set_event_loop(loop)
        loop.run_forever()

    loop_thread = threading.Thread(target=_loop_runner, name="controller-loop", daemon=True)
    loop_thread.start()

    async def _invoke() -> str:
        task = asyncio.create_task(wrapped(context, "hello"))
        await asyncio.to_thread(callback_started.wait)
        await asyncio.sleep(0)
        assert not task.done()
        callback_can_finish.set()
        return await asyncio.wait_for(task, timeout=1)

    try:
        output = asyncio.run(_invoke())
    finally:
        callback_can_finish.set()
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=2)
        loop.close()

    assert output == "done"
    assert result["finished"] is True
    assert result["thread"] == "controller-loop"
    assert result["platform"] == "telegram"
    assert result["value"] == "hello"


def test_dispatch_im_message_to_controller_loop_waits_for_standalone_wechat_without_context_platform():
    controller = Controller.__new__(Controller)
    loop = asyncio.new_event_loop()
    controller._loop = loop
    controller.im_client = type("WeChatBot", (), {"__module__": "modules.im.wechat"})()
    callback_started = threading.Event()
    callback_can_finish = threading.Event()
    result: dict[str, object] = {}

    async def callback(context, value: str) -> str:
        result["thread"] = threading.current_thread().name
        result["loop"] = asyncio.get_running_loop()
        result["value"] = value
        callback_started.set()
        await asyncio.to_thread(callback_can_finish.wait)
        result["finished"] = True
        return "done"

    wrapped = Controller._dispatch_im_message_to_controller_loop(controller, callback)
    context = SimpleNamespace(platform="", platform_specific={})

    def _loop_runner() -> None:
        asyncio.set_event_loop(loop)
        loop.run_forever()

    loop_thread = threading.Thread(target=_loop_runner, name="controller-loop", daemon=True)
    loop_thread.start()

    async def _invoke() -> str:
        task = asyncio.create_task(wrapped(context, "hello"))
        await asyncio.to_thread(callback_started.wait)
        await asyncio.sleep(0)
        assert not task.done()
        callback_can_finish.set()
        return await asyncio.wait_for(task, timeout=1)

    try:
        output = asyncio.run(_invoke())
    finally:
        callback_can_finish.set()
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=2)
        loop.close()

    assert output == "done"
    assert result["finished"] is True
    assert result["thread"] == "controller-loop"
    assert result["value"] == "hello"


def test_dispatch_to_controller_loop_can_gate_runtime_admission_on_recovery():
    controller = Controller.__new__(Controller)
    controller._loop = None
    called: list[str] = []

    async def scenario() -> None:
        controller._delivery_recovery_complete = asyncio.Event()

        async def callback(value: str) -> str:
            called.append(value)
            return value.upper()

        wrapped = Controller._dispatch_to_controller_loop(
            controller,
            callback,
            wait_for_owner_recovery=True,
        )
        task = asyncio.create_task(wrapped("hello"))
        await asyncio.sleep(0)
        assert not task.done()
        assert called == []
        controller._delivery_recovery_complete.set()
        assert await task == "HELLO"

    asyncio.run(scenario())
    assert called == ["hello"]


def test_dispatch_im_message_to_controller_loop_gates_admission_on_recovery():
    controller = Controller.__new__(Controller)
    controller._loop = None
    called: list[str] = []

    async def scenario() -> None:
        controller._delivery_recovery_complete = asyncio.Event()

        async def callback(_context, value: str) -> str:
            called.append(value)
            return value.upper()

        wrapped = Controller._dispatch_im_message_to_controller_loop(
            controller,
            callback,
            wait_for_owner_recovery=True,
        )
        context = SimpleNamespace(
            platform="telegram",
            platform_specific={"platform": "telegram"},
        )
        task = asyncio.create_task(wrapped(context, "hello"))
        await asyncio.sleep(0)
        assert not task.done()
        assert called == []
        controller._delivery_recovery_complete.set()
        assert await task == "HELLO"

    asyncio.run(scenario())
    assert called == ["hello"]


def test_setup_callbacks_gates_work_admission_but_not_runtime_evidence():
    controller = Controller.__new__(Controller)
    callback = AsyncMock()
    open_routing = AsyncMock()
    controller.command_handler = SimpleNamespace(
        handle_start=callback,
        handle_new=callback,
        handle_cwd=callback,
        handle_set_cwd=callback,
        handle_resume=callback,
        handle_setup=callback,
        handle_im_stop=callback,
        handle_bind=callback,
        handle_change_cwd_submission=callback,
    )
    controller.settings_handler = SimpleNamespace(
        handle_settings=callback,
        handle_routing=open_routing,
        handle_settings_update=callback,
        handle_routing_update=callback,
        handle_routing_modal_update=callback,
    )
    controller.message_handler = SimpleNamespace(handle_callback_query=callback)
    controller.session_handler = SimpleNamespace(
        handle_resume_session_submission=callback
    )
    controller._on_runtime_ready = callback
    controller._on_im_ready = callback
    registered: dict[str, object] = {}
    controller.im_client = SimpleNamespace(
        register_callbacks=lambda **kwargs: registered.update(kwargs)
    )

    controller._dispatch_to_controller_loop = Mock(
        side_effect=lambda target, *, wait_for_owner_recovery=False: (
            "controller",
            target,
            wait_for_owner_recovery,
        )
    )
    controller._dispatch_im_message_to_controller_loop = Mock(
        side_effect=lambda target, *, wait_for_owner_recovery=False, in_order=None, is_stop=None: (
            "message",
            target,
            wait_for_owner_recovery,
            in_order,
        )
    )

    Controller._setup_callbacks(controller)

    assert all(value[2] is True for value in registered["on_command"].values())
    # `/agent` opens the Agent settings the button does, on every platform.
    assert registered["on_command"]["agent"][1] is open_routing
    assert registered["on_message"][0] == "message" and registered["on_message"][2] is True
    # The word and the command keep one order: the next message waits for either.
    assert registered["on_command"]["stop"][3] is registered["on_message"][3] is not None
    for name in (
        "on_callback_query",
        "on_settings_update",
        "on_change_cwd",
        "on_routing_update",
        "on_routing_modal_update",
        "on_resume_session",
    ):
        assert registered[name][0::2] == ("controller", True)
    assert registered["on_ready"][0::2] == ("controller", False)
    assert registered["on_transport_ready"][0::2] == ("controller", False)


@pytest.mark.anyio
async def test_runtime_work_stack_stops_supervisor_after_service_failure() -> None:
    controller = Controller.__new__(Controller)
    controller._shutdown_tainted = False
    stopped: list[str] = []

    class _Service:
        def __init__(self, name: str, *, fail: bool = False) -> None:
            self.name = name
            self.fail = fail

        async def stop(self) -> None:
            stopped.append(self.name)
            if self.fail:
                raise RuntimeError(f"{self.name} failed")

    class _Supervisor:
        def quiesce(self) -> None:
            stopped.append("quiesce")

        async def stop(self) -> None:
            stopped.append("supervisor")

    controller.scheduled_task_service = _Service("tasks", fail=True)
    controller.watch_service = _Service("watch")
    controller.runtime_work_supervisor = _Supervisor()

    with pytest.raises(RuntimeError, match="runtime work stack shutdown failed"):
        await controller._stop_runtime_work_stack()

    assert stopped[0] == "quiesce"
    assert set(stopped[1:3]) == {"tasks", "watch"}
    assert stopped[3] == "supervisor"
    assert controller._shutdown_tainted is True


@pytest.mark.anyio
async def test_hfr_284_runtime_work_stack_joins_controller_lanes_before_service_teardown() -> None:
    """HFR-284: controller delivery recovery joins before final Turn owner release."""

    controller = Controller.__new__(Controller)
    controller._shutdown_tainted = False
    controller._runtime_work_tokens = [object()]
    join_entered = asyncio.Event()
    release_join = asyncio.Event()
    stopped: list[str] = []

    class _Service:
        def __init__(self, name: str) -> None:
            self.name = name

        async def stop(self) -> None:
            stopped.append(self.name)

    class _Supervisor:
        def quiesce(self) -> None:
            stopped.append("quiesce")

        def begin_unregister(self, _token):  # noqa: ANN001, ANN202
            async def _join() -> None:
                join_entered.set()
                await release_join.wait()
                stopped.append("controller-lanes")

            return asyncio.create_task(_join())

        async def stop(self) -> None:
            stopped.append("supervisor")

    controller.scheduled_task_service = _Service("tasks")
    controller.watch_service = _Service("watch")
    controller.runtime_work_supervisor = _Supervisor()

    shutdown = asyncio.create_task(controller._stop_runtime_work_stack())
    await asyncio.wait_for(join_entered.wait(), 1)
    assert stopped == ["quiesce"]

    release_join.set()
    await shutdown

    assert stopped[1] == "controller-lanes"
    assert set(stopped[2:4]) == {"tasks", "watch"}
    assert stopped[4] == "supervisor"
    assert controller._runtime_work_tokens == []


@pytest.mark.anyio
async def test_runtime_work_stack_drains_run_activity_before_executor_stop() -> None:
    controller = Controller.__new__(Controller)
    controller._shutdown_tainted = False
    controller._runtime_work_tokens = []
    stopped: list[str] = []

    class _Dispatcher:
        async def drain_agent_run_activity(self) -> None:
            stopped.append("activity")

        async def drain_close_after_runtime(self) -> None:
            stopped.append("close-after")

    class _Service:
        def __init__(self, name: str) -> None:
            self.name = name

        async def stop(self) -> None:
            stopped.append(self.name)

    class _Supervisor:
        def quiesce(self) -> None:
            stopped.append("quiesce")

        async def stop(self) -> None:
            stopped.append("supervisor")

    controller.message_dispatcher = _Dispatcher()
    controller.model_hub_service = _Service("model-hub")
    controller.scheduled_task_service = _Service("tasks")
    controller.watch_service = _Service("watch")
    controller.runtime_work_supervisor = _Supervisor()

    await controller._stop_runtime_work_stack()

    assert stopped[0:2] == ["quiesce", "activity"]
    assert set(stopped[2:5]) == {"model-hub", "tasks", "watch"}
    assert stopped[5:7] == ["close-after", "supervisor"]


@pytest.mark.anyio
async def test_runtime_work_stack_waits_for_close_after_before_loop_shutdown() -> None:
    controller = Controller.__new__(Controller)
    controller._shutdown_tainted = False
    controller._runtime_work_tokens = []
    entered = asyncio.Event()
    release = asyncio.Event()
    stopped: list[str] = []

    class _Dispatcher:
        async def drain_close_after_runtime(self) -> None:
            entered.set()
            await release.wait()
            stopped.append("close-after")

    class _Service:
        async def stop(self) -> None:
            stopped.append("service")

    class _Supervisor:
        def quiesce(self) -> None:
            stopped.append("quiesce")

        async def stop(self) -> None:
            stopped.append("supervisor")

    controller.message_dispatcher = _Dispatcher()
    controller.scheduled_task_service = _Service()
    controller.runtime_work_supervisor = _Supervisor()
    shutdown = asyncio.create_task(controller._stop_runtime_work_stack())
    await asyncio.wait_for(entered.wait(), timeout=1)
    assert not shutdown.done()
    assert stopped == ["quiesce", "service"]
    release.set()
    await shutdown
    assert stopped[-2:] == ["close-after", "supervisor"]


@pytest.mark.anyio
async def test_runtime_work_stack_does_not_drain_after_task_service_failure() -> None:
    controller = Controller.__new__(Controller)
    controller._shutdown_tainted = False
    controller._runtime_work_tokens = []
    drain = AsyncMock()
    stopped: list[str] = []

    class _Service:
        async def stop(self) -> None:
            raise RuntimeError("Run settlement failed")

    class _Supervisor:
        def quiesce(self) -> None:
            stopped.append("quiesce")

        async def stop(self) -> None:
            stopped.append("supervisor")

    controller.message_dispatcher = SimpleNamespace(drain_close_after_runtime=drain)
    controller.scheduled_task_service = _Service()
    controller.runtime_work_supervisor = _Supervisor()

    with pytest.raises(RuntimeError, match="runtime work stack shutdown failed") as exc:
        await controller._stop_runtime_work_stack()
    assert str(exc.value.__cause__) == "Run settlement failed"
    drain.assert_not_awaited()
    assert stopped == ["quiesce", "supervisor"]


def test_request_shutdown_keeps_loop_owned_supervisor_join_alive_after_grace(monkeypatch) -> None:
    """HFR-178: loop-owned shutdown retains supervisor join past outer grace."""

    controller = Controller.__new__(Controller)
    loop = asyncio.new_event_loop()
    controller._loop = loop
    controller._shutdown_requested = False
    controller._shutdown_task = None
    controller._shutdown_tainted = False
    controller._runtime_work_shutdown_grace_seconds = 0.0
    grace_exceeded = threading.Event()
    monkeypatch.setattr("core.controller.logger.critical", lambda *_: grace_exceeded.set())
    release = threading.Event()
    join_started = threading.Event()
    join_completed = threading.Event()

    class _Supervisor:
        async def stop(self) -> None:
            join_started.set()
            await asyncio.to_thread(release.wait)
            join_completed.set()

    controller.runtime_work_supervisor = _Supervisor()

    thread = threading.Thread(target=loop.run_forever, name="controller-loop")
    loop_running = threading.Event()
    loop.call_soon(loop_running.set)
    thread.start()
    try:
        assert loop_running.wait(timeout=2)
        controller.request_shutdown("test")
        assert grace_exceeded.wait(timeout=2)
        assert join_started.wait(timeout=2)
        assert controller._shutdown_tainted is True
        assert thread.is_alive()
        assert controller.service_lock_safe_to_release is False
        release.set()
        thread.join(timeout=2)
        assert not thread.is_alive()
        assert join_completed.is_set()
        assert controller._shutdown_tainted is True
        assert controller.service_lock_safe_to_release is False
    finally:
        release.set()
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)
        loop.close()


def test_im_show_checkpoint_lifecycle_spans_real_start_to_terminal_result(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    controller = Controller.__new__(Controller)
    updated_threads = []
    emitted_messages = []
    linked_messages = []

    class _Dispatcher:
        def update_thread_message_id(self, context) -> None:
            updated_threads.append(context)

        async def emit_agent_message(self, **kwargs):
            emitted_messages.append(kwargs)
            return "result-1"

    controller.message_dispatcher = _Dispatcher()
    controller.sessions = SimpleNamespace(
        find_session_for_anchor=lambda session_key, anchor: {"id": "ses_im"}
        if (session_key, anchor) == ("slack:C", "anchor")
        else None
    )
    controller.agent_service = SimpleNamespace(emit_matches_runtime_turn=lambda _context: True)
    controller._get_session_key = lambda context: f"{context.platform}:{context.channel_id}"
    checkpoint_service = ShowGitCheckpointService(ResolvedGit(path=Path("/usr/bin/git"), source="system"))
    checkpoint_bus = InboxEventBus()
    checkpoint_service.start(checkpoint_bus)
    controller.show_git_checkpoint_service = checkpoint_service
    controller.session_turns = SessionTurnManager(controller)
    monkeypatch.setattr(
        "core.message_mirror.link_inbound_message_session",
        lambda **kwargs: linked_messages.append(kwargs) or True,
    )
    context = MessageContext(
        user_id="U",
        channel_id="C",
        platform="slack",
        message_id="msg-1",
        platform_specific={},
    )
    context.platform_specific["turn_base_session_id"] = "anchor"
    lifecycle = []
    subscription_id = checkpoint_bus.subscribe_callback(
        lambda event_type, data: lifecycle.append((event_type, data))
        if event_type in {"turn.start", "turn.end"}
        else None
    )
    try:
        controller.session_turns.on_running(context)
        controller.update_thread_message_id(context)
        detached_result = asyncio.run(
            controller.emit_agent_message(
                context,
                "result",
                "activity finished",
                output=MessageOutput(completes_turn=False, detached=True),
            )
        )
        assert lifecycle == [("turn.start", {"session_id": "ses_im"})]
        first_result = asyncio.run(controller.emit_agent_message(context, "result", "done"))
        controller.session_turns.on_terminal_result(context, is_error=False)
        controller.session_turns.on_terminal_delivery_complete(context)
        second_result = asyncio.run(controller.emit_agent_message(context, "result", "duplicate"))
        controller.session_turns.on_terminal_result(context, is_error=False)
        controller.session_turns.on_terminal_delivery_complete(context)
    finally:
        checkpoint_bus.unsubscribe(subscription_id)
        checkpoint_service.stop()

    assert detached_result == "result-1"
    assert first_result == "result-1"
    assert second_result == "result-1"
    assert updated_threads == [context]
    assert len(emitted_messages) == 3
    assert emitted_messages[0]["output"] == MessageOutput(completes_turn=False, detached=True)
    assert context.platform_specific["agent_session_id"] == "ses_im"
    assert linked_messages == [
        {
            "platform": "slack",
            "native_message_id": "msg-1",
            "session_id": "ses_im",
            "scope_id": "slack::channel::C",
        }
    ]
    assert lifecycle == [
        ("turn.start", {"session_id": "ses_im"}),
        ("turn.end", {"session_id": "ses_im"}),
    ]


def test_first_im_show_turn_adopts_on_terminal_after_backend_binds_session(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    controller = Controller.__new__(Controller)
    linked_messages = []

    class _Dispatcher:
        def update_thread_message_id(self, _context) -> None:
            return None

        async def emit_agent_message(self, **_kwargs):
            return "result-1"

    controller.message_dispatcher = _Dispatcher()
    controller.sessions = SimpleNamespace(find_session_for_anchor=lambda _session_key, _anchor: None)
    controller.agent_service = SimpleNamespace(emit_matches_runtime_turn=lambda _context: True)
    controller._get_session_key = lambda context: f"{context.platform}:{context.channel_id}"
    checkpoint_service = ShowGitCheckpointService(ResolvedGit(path=Path("/usr/bin/git"), source="system"))
    checkpoint_bus = InboxEventBus()
    checkpoint_service.start(checkpoint_bus)
    controller.show_git_checkpoint_service = checkpoint_service
    controller.session_turns = SessionTurnManager(controller)
    monkeypatch.setattr(
        "core.message_mirror.link_inbound_message_session",
        lambda **kwargs: linked_messages.append(kwargs) or True,
    )
    context = MessageContext(
        user_id="U",
        channel_id="C",
        platform="slack",
        message_id="msg-new",
        platform_specific={},
    )
    context.platform_specific["turn_base_session_id"] = "new-anchor"
    lifecycle = []
    subscription_id = checkpoint_bus.subscribe_callback(
        lambda event_type, data: lifecycle.append((event_type, data))
        if event_type in {"turn.start", "turn.end"}
        else None
    )
    try:
        controller.session_turns.on_running(context)
        controller.update_thread_message_id(context)
        assert lifecycle == []
        context.platform_specific["agent_session_id"] = "ses_new_im"
        asyncio.run(controller.emit_agent_message(context, "result", "done"))
        controller.session_turns.on_terminal_result(context, is_error=False)
        controller.session_turns.on_terminal_delivery_complete(context)
    finally:
        checkpoint_bus.unsubscribe(subscription_id)
        checkpoint_service.stop()

    assert lifecycle == [("turn.end", {"session_id": "ses_new_im"})]
    assert linked_messages == [
        {
            "platform": "slack",
            "native_message_id": "msg-new",
            "session_id": "ses_new_im",
            "scope_id": "slack::channel::C",
        }
    ]


def test_terminal_checkpoint_runs_after_dispatcher_delivery() -> None:
    controller = Controller.__new__(Controller)
    order = []

    class _CheckpointService:
        @staticmethod
        def begin_turn(_controller, _context) -> None:
            order.append("checkpoint-start")

        @staticmethod
        def end_turn(_context) -> None:
            order.append("checkpoint-end")

    class _Dispatcher:
        async def emit_agent_message(self, **kwargs):
            controller.session_turns.on_terminal_result(kwargs["context"], is_error=False)
            order.append("delivered")
            return "result-1"

    controller.show_git_checkpoint_service = _CheckpointService()
    controller.message_dispatcher = _Dispatcher()
    controller.set_agent_status = lambda _session_id, _status: None
    controller.session_turns = SessionTurnManager(controller)
    context = MessageContext(
        user_id="U",
        channel_id="C",
        platform="slack",
        platform_specific={"agent_session_id": "ses_delivery_order"},
    )

    controller.session_turns.on_running(context)
    result = asyncio.run(controller.emit_agent_message(context, "result", "done"))

    assert result == "result-1"
    assert order == ["checkpoint-start", "delivered", "checkpoint-end"]


def test_terminal_delivery_failure_keeps_turn_owner_live() -> None:
    controller = Controller.__new__(Controller)
    completed: list[MessageContext] = []

    class _Dispatcher:
        @staticmethod
        async def emit_agent_message(**_kwargs):
            raise RuntimeError("Workbench run output was not durably persisted")

    controller.message_dispatcher = _Dispatcher()
    controller.session_turns = SimpleNamespace(
        on_terminal_delivery_complete=lambda context: completed.append(context)
    )
    context = MessageContext(
        user_id="U",
        channel_id="C",
        platform="avibe",
        platform_specific={"turn_token": "turn-live"},
    )

    with pytest.raises(RuntimeError, match="not durably persisted"):
        asyncio.run(controller.emit_agent_message(context, "result", "done"))

    assert completed == []
def test_cleanup_sync_settles_the_internal_server_task(tmp_path, monkeypatch) -> None:
    """Shutdown must cancel the task, not just abandon it.

    Leaving it pending meant the done callback that records "stopped" never
    ran, so ``internal-server.json`` kept "ready" and ``vibe status`` reported a
    ready internal server against a service that no longer existed.
    """

    from config import paths
    from core import internal_server

    status_path = tmp_path / "runtime" / "internal-server.json"
    monkeypatch.setattr(paths, "get_internal_server_status_path", lambda: status_path)

    controller = Controller.__new__(Controller)
    loop = asyncio.new_event_loop()
    controller._loop = loop

    class _Stopper:
        async def stop(self) -> None:
            return None

    controller.scheduled_task_service = _Stopper()
    controller.watch_service = _Stopper()
    controller.runtime_command_watcher = _Stopper()
    controller.update_checker = type("UpdateChecker", (), {"stop": lambda self: None})()
    controller.receiver_tasks = {}
    controller.im_client = None
    controller._im_thread = None

    async def never_returns() -> None:
        await asyncio.Event().wait()

    task = loop.create_task(never_returns())
    controller._internal_server_task = task

    try:
        controller.cleanup_sync()
    finally:
        loop.close()

    assert task.cancelled()
    assert controller._internal_server_task is None
    assert json.loads(status_path.read_text(encoding="utf-8"))["state"] == "stopped"


def test_cleanup_sync_stops_watch_service_on_stopped_loop() -> None:
    """Shutdown settles consumers before their shared supervisor."""

    controller = Controller.__new__(Controller)
    loop = asyncio.new_event_loop()
    controller._loop = loop
    stopped: dict[str, bool] = {
        "watch": False,
        "tasks": False,
        "supervisor": False,
        "runtime": False,
    }
    stop_order: list[str] = []

    class _Stopper:
        def __init__(self, key: str) -> None:
            self.key = key

        async def stop(self) -> None:
            stopped[self.key] = True
            stop_order.append(self.key)

    class _Supervisor(_Stopper):
        def quiesce(self) -> None:
            stop_order.append("quiesce")

        async def run_sync(self, operation):  # noqa: ANN001, ANN202
            assert not stopped["supervisor"]
            return operation()

    class _WatchStopper(_Stopper):
        async def stop(self) -> None:
            await controller.runtime_work_supervisor.run_sync(lambda: None)
            await super().stop()

    controller.scheduled_task_service = _Stopper("tasks")
    controller.runtime_work_supervisor = _Supervisor("supervisor")
    controller.watch_service = _WatchStopper("watch")
    controller.runtime_command_watcher = _Stopper("runtime")

    loop.run_until_complete(asyncio.sleep(0))
    controller.update_checker = type("UpdateChecker", (), {"stop": lambda self: None})()
    controller.receiver_tasks = {}
    controller.im_client = None
    controller._im_thread = None

    try:
        controller.cleanup_sync()
    finally:
        loop.close()

    assert stopped["tasks"] is True
    assert stopped["watch"] is True
    assert stopped["supervisor"] is True
    assert stopped["runtime"] is True
    assert stop_order[0] == "quiesce"
    assert set(stop_order[1:3]) == {"tasks", "watch"}
    assert stop_order[3] == "supervisor"


def test_cleanup_sync_makes_a_last_attempt_at_pending_backend_teardowns() -> None:
    """A disabled backend's failed stop has no owner once the idle sweep is gone.

    Its agent is out of routing, so service shutdown must retry it rather than
    leave the process running without any controller.
    """
    from modules.agents.service import AgentService

    controller = Controller.__new__(Controller)
    loop = asyncio.new_event_loop()
    controller._loop = loop

    class _Stopper:
        async def stop(self) -> None:
            return None

    controller.scheduled_task_service = _Stopper()
    controller.watch_service = _Stopper()
    controller.runtime_command_watcher = _Stopper()
    controller.update_checker = type("UpdateChecker", (), {"stop": lambda self: None})()
    controller.receiver_tasks = {}
    controller.im_client = None
    controller._im_thread = None
    controller.agent_service = AgentService(controller=controller)
    attempts: list[str] = []

    async def stop_disabled_codex() -> None:
        attempts.append("stop")
        if len(attempts) == 1:
            raise RuntimeError("app-server survived")

    loop.run_until_complete(controller.agent_service.run_until_done("disabled:codex", stop_disabled_codex))
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        controller.cleanup_sync()
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()

    assert attempts == ["stop", "stop"]
    assert controller.agent_service._pending_operations == {}


def test_cleanup_sync_overlaps_independent_teardowns_after_runtime_work_drains(monkeypatch) -> None:
    """IM, Show Git, and backend teardowns overlap while respecting drain ordering."""

    controller = Controller.__new__(Controller)
    loop = asyncio.new_event_loop()
    controller._loop = loop
    monkeypatch.setattr("modules.agents.opencode.server.stop_owned_generations_sync", lambda: None)
    monkeypatch.setattr("modules.agents.model_hub.drain_turn_mode_stamps", lambda timeout=2.0: None)

    order: list[str] = []
    # Both Show Git stop and IM stop must enter concurrently; a serial implementation
    # deadlocks this barrier until timeout.
    bg_barrier = threading.Barrier(2, timeout=3.0)
    # Both backend shutdowns must overlap on the loop; a serial implementation
    # cannot meet this barrier.
    backend_barrier = asyncio.Event()
    backends_entered = 0

    class _Stopper:
        async def stop(self) -> None:
            return None

    class _DoneTask:
        def done(self) -> bool:
            return True

        def __await__(self):
            async def _noop():
                return None

            return _noop().__await__()

    class _ShowGitService:
        def stop(self) -> None:
            order.append("show_git_enter")
            bg_barrier.wait()
            order.append("show_git_exit")

    class _ImClient:
        def stop(self) -> None:
            order.append("im_enter")
            bg_barrier.wait()
            order.append("im_exit")

    class _Backend:
        def __init__(self, name: str) -> None:
            self.name = name

        async def shutdown_runtime(self) -> None:
            nonlocal backends_entered
            backends_entered += 1
            if backends_entered == 2:
                backend_barrier.set()
            await asyncio.wait_for(backend_barrier.wait(), timeout=3.0)
            order.append(f"backend:{self.name}")

    controller._runtime_work_shutdown_task = _DoneTask()
    controller.scheduled_task_service = _Stopper()
    controller.watch_service = _Stopper()
    controller.runtime_command_watcher = _Stopper()
    controller.update_checker = type("UpdateChecker", (), {"stop": lambda self: None})()
    controller.show_git_checkpoint_service = _ShowGitService()
    controller.im_client = _ImClient()
    controller._im_thread = None
    controller.receiver_tasks = {}
    controller.agent_service = SimpleNamespace(
        agents={"codex": _Backend("codex"), "antigravity": _Backend("antigravity")},
        retry_pending=AsyncMock(),
    )

    try:
        controller.cleanup_sync()
    finally:
        loop.close()

    assert {"show_git_exit", "im_exit", "backend:codex", "backend:antigravity"} <= set(order)
    controller.agent_service.retry_pending.assert_awaited_once()


def test_im_runtime_exit_during_cleanup_sync_does_not_abort_loop_phases(monkeypatch) -> None:
    """Exiting _run_im_runtime() must not stop the loop once cleanup_sync owns it."""

    controller = Controller.__new__(Controller)
    loop = asyncio.new_event_loop()
    controller._loop = loop
    monkeypatch.setattr("modules.agents.opencode.server.stop_owned_generations_sync", lambda: None)
    monkeypatch.setattr("modules.agents.model_hub.drain_turn_mode_stamps", lambda timeout=2.0: None)

    im_stopped = threading.Event()
    im_thread_exited = threading.Event()
    backend_completed = False

    class _ImClient:
        def run(self) -> None:
            im_stopped.wait(timeout=3.0)

        def stop(self) -> None:
            im_stopped.set()

    class _DoneTask:
        def done(self) -> bool:
            return True

        def __await__(self):
            async def _noop():
                return None

            return _noop().__await__()

    class _Stopper:
        async def stop(self) -> None:
            return None

    class _SlowBackend:
        async def shutdown_runtime(self) -> None:
            nonlocal backend_completed
            # Wait until _run_im_runtime has exited and posted its loop callback;
            # yielding to the loop would fail with RuntimeError if loop.stop() ran.
            deadline = time.monotonic() + 3.0
            while not im_thread_exited.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.02)
            backend_completed = True

    controller.im_client = _ImClient()

    def _run_im() -> None:
        try:
            controller._run_im_runtime()
        finally:
            im_thread_exited.set()

    im_thread = threading.Thread(target=_run_im, daemon=True)
    im_thread.start()
    controller._im_thread = im_thread
    controller._runtime_work_shutdown_task = _DoneTask()
    controller.scheduled_task_service = _Stopper()
    controller.watch_service = _Stopper()
    controller.runtime_command_watcher = _Stopper()
    controller.update_checker = type("UpdateChecker", (), {"stop": lambda self: None})()
    controller.receiver_tasks = {}
    controller.agent_service = SimpleNamespace(
        agents={"codex": _SlowBackend()},
        retry_pending=AsyncMock(),
    )

    try:
        controller.cleanup_sync()
    finally:
        loop.close()

    assert im_thread_exited.is_set()
    assert backend_completed is True
    assert not getattr(controller, "_shutdown_tainted", False)


def test_cleanup_sync_does_not_submit_async_im_shutdown_to_transiently_running_stopped_loop(monkeypatch) -> None:
    """Normal stopped-loop cleanup must not race run_until_complete() and stall 5s on im_client.shutdown()."""

    controller = Controller.__new__(Controller)
    loop = asyncio.new_event_loop()
    controller._loop = loop
    monkeypatch.setattr("modules.agents.opencode.server.stop_owned_generations_sync", lambda: None)
    monkeypatch.setattr("modules.agents.model_hub.drain_turn_mode_stamps", lambda timeout=2.0: None)

    phase_entered = threading.Event()
    im_stop_ran = threading.Event()
    async_shutdown_called = False

    class _ImClient:
        def stop(self) -> None:
            # Wait until run_until_complete() has flipped loop.is_running() to True.
            phase_entered.wait(timeout=3.0)
            im_stop_ran.set()

        async def shutdown(self) -> None:
            nonlocal async_shutdown_called
            async_shutdown_called = True
            await asyncio.to_thread(time.sleep, 0.05)

    class _DoneTask:
        def done(self) -> bool:
            return True

        def __await__(self):
            async def _noop():
                return None

            return _noop().__await__()

    class _Stopper:
        async def stop(self) -> None:
            phase_entered.set()
            deadline = time.monotonic() + 3.0
            while not im_stop_ran.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.005)

    controller.im_client = _ImClient()
    controller._im_thread = None
    controller._runtime_work_shutdown_task = _DoneTask()
    controller.scheduled_task_service = _Stopper()
    controller.watch_service = _Stopper()
    controller.runtime_command_watcher = _Stopper()
    controller.update_checker = type("UpdateChecker", (), {"stop": lambda self: None})()
    controller.receiver_tasks = {}

    started = time.monotonic()
    try:
        controller.cleanup_sync()
    finally:
        loop.close()
    elapsed = time.monotonic() - started

    assert im_stop_ran.is_set()
    assert async_shutdown_called is False
    assert elapsed < 2.0


def test_cleanup_sync_isolates_cancelled_coroutine_in_same_phase(monkeypatch) -> None:
    """A CancelledError in one cleanup coroutine must not abort sibling cleanups in the same phase."""

    controller = Controller.__new__(Controller)
    loop = asyncio.new_event_loop()
    controller._loop = loop
    monkeypatch.setattr("modules.agents.opencode.server.stop_owned_generations_sync", lambda: None)
    monkeypatch.setattr("modules.agents.model_hub.drain_turn_mode_stamps", lambda timeout=2.0: None)

    sibling_ran = False

    class _Stopper:
        async def stop(self) -> None:
            return None

    class _CancellingBackend:
        async def shutdown_runtime(self) -> None:
            raise asyncio.CancelledError("simulated cancel")

    class _SiblingBackend:
        async def shutdown_runtime(self) -> None:
            nonlocal sibling_ran
            await asyncio.sleep(0.01)
            sibling_ran = True

    controller.scheduled_task_service = _Stopper()
    controller.watch_service = _Stopper()
    controller.runtime_command_watcher = _Stopper()
    controller.update_checker = type("UpdateChecker", (), {"stop": lambda self: None})()
    controller.im_client = None
    controller._im_thread = None
    controller.receiver_tasks = {}
    controller.agent_service = SimpleNamespace(
        agents={"codex": _CancellingBackend(), "antigravity": _SiblingBackend()},
        retry_pending=AsyncMock(),
    )

    try:
        controller.cleanup_sync()
    finally:
        loop.close()

    assert sibling_ran is True
    assert not getattr(controller, "_shutdown_tainted", False)
    controller.agent_service.retry_pending.assert_awaited_once()


def test_cleanup_sync_outer_timeout_taints_when_running_loop_is_wedged(monkeypatch) -> None:
    """A wedged running loop must hit the outer future timeout and mark shutdown tainted."""
    from core import configured_backend_runtime as configured

    controller = Controller.__new__(Controller)
    loop = asyncio.new_event_loop()
    controller._loop = loop
    monkeypatch.setattr("modules.agents.opencode.server.stop_owned_generations_sync", lambda: None)
    monkeypatch.setattr("modules.agents.model_hub.drain_turn_mode_stamps", lambda timeout=2.0: None)
    monkeypatch.setattr(configured, "CONTROLLER_SHUTDOWN_SECONDS", 0.05)

    loop_wedged = threading.Event()
    unblock_loop = threading.Event()

    def _wedge_loop() -> None:
        loop_wedged.set()
        unblock_loop.wait(timeout=3.0)

    class _Stopper:
        async def stop(self) -> None:
            return None

    class _DoneTask:
        def done(self) -> bool:
            return True

        def __await__(self):
            async def _noop():
                return None

            return _noop().__await__()

    class _WedgeBeforePhase3:
        def get(self, name: str):
            if name == "codex":
                loop.call_soon_threadsafe(_wedge_loop)
                loop_wedged.wait(timeout=2.0)
            return None

    controller._runtime_work_shutdown_task = _DoneTask()
    controller.scheduled_task_service = _Stopper()
    controller.watch_service = _Stopper()
    controller.runtime_command_watcher = _Stopper()
    controller.update_checker = type("UpdateChecker", (), {"stop": lambda self: None})()
    controller.im_client = None
    controller._im_thread = None
    controller.receiver_tasks = {}
    class _AgentService:
        agents = _WedgeBeforePhase3()

        @property
        def retry_pending(self):
            # Phase 3 already returned on outer timeout; release the wedged loop
            # before Phase 4 runs.
            unblock_loop.set()
            return AsyncMock()

    controller.agent_service = _AgentService()

    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    started = time.monotonic()
    try:
        controller.cleanup_sync()
    finally:
        unblock_loop.set()
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        # Drain cancelled tasks on the stopped loop before closing.
        pending = asyncio.all_tasks(loop)
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.close()
    elapsed = time.monotonic() - started

    assert loop_wedged.is_set()
    assert getattr(controller, "_shutdown_tainted", False) is True
    assert elapsed < 2.5
