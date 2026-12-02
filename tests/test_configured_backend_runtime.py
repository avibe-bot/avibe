"""A saved registry definition, not a caller-provided ID or command, owns each runtime."""
import asyncio
import shlex
import subprocess
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from config import paths
from core import configured_backend_runtime as configured
from core.backend_restart import BackendRestartCoordinator
from core.controller import Controller
from modules.agents.acp.agent import ConfiguredAcpAgent
from modules.agents.service import AgentService
from storage import configured_assistants as registry
from storage.db import get_cached_sqlite_engine
from tests.helpers.antigravity_harness import FakeController, app_config, make_request
from tests.helpers.fake_acp_server import fake_acp_server_command


@pytest.mark.asyncio
async def test_live_registry_owns_launch_edit_and_retirement(sqlite_schema_db_factory, tmp_path):
    engine = get_cached_sqlite_engine(sqlite_schema_db_factory(paths.get_sqlite_state_path()))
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
