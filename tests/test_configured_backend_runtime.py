"""A saved registry definition, not a caller-provided ID or command, owns each runtime."""
import asyncio
import shlex
import subprocess
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import psutil
import pytest

from config import paths
from core import configured_backend_runtime as configured
from core.backend_restart import BackendRestartCoordinator
from core.controller import Controller
from modules.agents.acp.agent import ConfiguredAcpAgent
from modules.agents.acp.client import AcpClient
from modules.agents.service import AgentService
from storage import configured_assistants as registry
from storage.db import get_cached_sqlite_engine
from tests.helpers.antigravity_harness import FakeController, app_config, make_request
from tests.helpers.fake_acp_server import fake_acp_server_command


pytestmark = pytest.mark.usefixtures("configured_service_lock")


@pytest.mark.asyncio
async def test_live_registry_owns_launch_edit_and_retirement(tmp_path):
    engine = get_cached_sqlite_engine(paths.get_sqlite_state_path())
    ctl = FakeController(app_config(None))
    ctl.agent_service = AgentService(ctl)
    ctl.session_turns = SimpleNamespace(
        active_runtime_session_ids_for_backend=Mock(return_value={"stale-session"}),
        release_for_backend_refresh=AsyncMock(),
    )
    renew_builtin = AsyncMock()
    ctl.backend_restart_coordinator = BackendRestartCoordinator(ctl, AsyncMock(), renew=renew_builtin)

    def verified(state):
        argv = fake_acp_server_command(state_file=state, config={"agentCapabilities": {}, "legacyModels": False, "configOptions": []})
        command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
        return registry.CheckedCommand(command, False, [])

    async def reconcile(backend):
        result = await Controller.reconcile_agent_backends(ctl, [backend, backend])
        assert result["backends"] == [backend]
        return result["states"][backend]

    old_file, new_file = tmp_path / "old state", tmp_path / "new state"
    with engine.begin() as conn:
        first = registry.create(conn, name="One", verified=verified(old_file))
        second = registry.create(conn, name="Two", verified=verified(new_file), enabled=False)
    configured.register_enabled(ctl)
    assert set(ctl.agent_service.agents) == {first} and not old_file.exists()
    adapter = ctl.agent_service.get(first)
    assert isinstance(adapter, ConfiguredAcpAgent)
    try:
        def request(msg, anchor="one"):
            return make_request(message=msg, workdir=tmp_path, model=None, base_session_id=anchor)

        await adapter.handle_message(request("first"))
        assert old_file.is_file() and not new_file.exists()
        active = asyncio.create_task(adapter.handle_message(request("wait_cancel")))
        await asyncio.wait_for(ctl.token_noted.wait(), 20)
        with engine.begin() as conn:
            registry.change(conn, first, verified=verified(new_file))
        assert await reconcile(first) == "restarted"
        assert ctl.agent_service.get(first) is adapter and not active.done()
        await adapter.handle_message(request("new turn", "two"))
        assert new_file.is_file() and not active.done()
        with engine.begin() as conn:
            registry.change(conn, first, enabled=False)
        # Even before the IPC request arrives, a cached adapter cannot admit the disabled definition.
        with pytest.raises(KeyError):
            await ctl.backend_restart_coordinator.admit_configured(adapter)
        assert await reconcile(first) == "disabled"
        assert first not in ctl.agent_service.agents
        await asyncio.wait_for(active, 20)
        ctl.session_turns.release_for_backend_refresh.assert_awaited_with(
            backend=first, base_session_ids={"stale-session"}, settled_by="backend_disabled",
        )
        with engine.begin() as conn:
            registry.change(conn, second, enabled=True)
        assert await reconcile(second) == "restarted" and ctl.agent_service.get(second).name == second
        with engine.begin() as conn:
            registry.remove(conn, second)
        assert await reconcile(second) == "absent"
        assert await reconcile(second) == "absent" and not ctl.agent_service.agents
        renew_builtin.assert_not_awaited()
    finally:
        await adapter.shutdown_runtime()
        for other in ctl.agent_service.agents.values():
            await other.shutdown_runtime()


@pytest.mark.asyncio
@pytest.mark.parametrize("controller_stop", [True, False], ids=["controller-shutdown", "disable-receipt"])
async def test_teardown_joins_all_owned_peers_before_return(tmp_path, monkeypatch, controller_stop):
    """Four EOF-resistant processes, including a close whose original waiter was cancelled."""
    ctl = FakeController(app_config(None))
    ctl.agent_service = AgentService(ctl)
    ctl.session_turns = SimpleNamespace(active_runtime_session_ids_for_backend=lambda _: set(),
                                        release_for_backend_refresh=AsyncMock())
    ctl.backend_restart_coordinator = BackendRestartCoordinator(ctl, AsyncMock(), renew=AsyncMock())
    first = "assistant-1234567890abcdef"
    ids = [first, "assistant-1234567890abcdee"] if controller_stop else [first]
    clients = []
    real_close = AcpClient.close
    entered, all_entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    finish_first, others_finished = asyncio.Event(), asyncio.Event()
    started, finished = set(), set()

    async def gated_close(client, **kwargs):
        assert client not in started, "two concurrent closes for one process"
        detached = not started
        started.add(client)
        entered.set()
        if len(started) == 4:
            all_entered.set()
        await release.wait()
        if detached:
            await finish_first.wait()
        await real_close(client, **kwargs)
        finished.add(client)
        if len(finished) == 3:
            others_finished.set()

    operation = None
    try:
        for backend in ids:
            argv = fake_acp_server_command(config={"holdAfterEof": True})
            configured.register(ctl, backend, tuple(argv))
            agent = ctl.agent_service.get(backend)
            for i in range(4 // len(ids)):
                await agent.handle_message(make_request(message="say:ready", workdir=tmp_path, base_session_id=str(i)))
            clients.extend(s.client for s in agent._sessions.values())
        pids = [c.pid for c in clients]
        assert len(set(pids)) == 4 and all(pid and psutil.pid_exists(pid) for pid in pids)
        monkeypatch.setattr(AcpClient, "close", gated_close)
        closing = asyncio.create_task(ctl.agent_service.get(first).end_session("0"))
        await asyncio.wait_for(entered.wait(), 3)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing

        receipt_dir = paths.get_state_dir() / "configured-acp-children"
        assert len(list(receipt_dir.rglob("*.json"))) == 4
        if controller_stop:
            controller = Controller.__new__(Controller)
            controller._loop = asyncio.get_running_loop()
            controller.agent_service = ctl.agent_service
            controller.backend_restart_coordinator = ctl.backend_restart_coordinator
            controller.scheduled_task_service = controller.watch_service = controller.runtime_command_watcher = SimpleNamespace(stop=AsyncMock())
            controller.update_checker = SimpleNamespace(stop=lambda: None)
            controller.receiver_tasks = {}
            controller.im_client = controller._im_thread = None
            monkeypatch.setattr("modules.agents.opencode.server.stop_owned_generations_sync", lambda: None)
            operation = asyncio.create_task(asyncio.to_thread(controller.cleanup_sync))
        else:
            monkeypatch.setattr(configured, "definitions", lambda backend: [{"id": backend, "enabled": False}])
            operation = asyncio.create_task(Controller.reconcile_agent_backends(ctl, [first]))
        # A serial implementation cannot cross this barrier; it is not a speed benchmark.
        await asyncio.wait_for(all_entered.wait(), 6)
        assert not operation.done()
        release.set()
        await asyncio.wait_for(others_finished.wait(), 8)
        assert len(list(receipt_dir.rglob("*.json"))) == 1
        assert not operation.done()
        finish_first.set()
        result = await asyncio.wait_for(asyncio.shield(operation), configured.CONTROLLER_SHUTDOWN_SECONDS)
        if controller_stop:
            assert not getattr(controller, "_shutdown_tainted", False)
        else:
            assert result["states"] == {first: "disabled"}
        assert not any(psutil.pid_exists(pid) for pid in pids)
        assert not list(receipt_dir.rglob("*.json"))
    finally:
        release.set()
        finish_first.set()
        if operation is not None:
            await asyncio.gather(operation, return_exceptions=True)
        # Clean only this fixture's process handles if an assertion regresses.
        await asyncio.gather(*(real_close(c, graceful_timeout=0.1, terminate_timeout=0.1) for c in clients))
