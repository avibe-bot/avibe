"""The Desktop-only launcher bridge never resolves a remote or represented caller."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from tests.test_ui_session_stream import isolated_state  # noqa: F401
from vibe import authorization, cli, desktop_runtime, internal_client

RUNTIME_ID = "a" * 64
TOKEN = "da1ca40a-4214-420d-b1d8-58a2d00f1470"
OLD = "da1ca40a-4214-420d-b1d8-58a2d00f1471"
WORKER = "da1ca40a-4214-420d-b1d8-58a2d00f1472"
NEW = "da1ca40a-4214-420d-b1d8-58a2d00f1473"
INSTANCE = "1" * 32


def args(operation="prepare"):
    return [operation, TOKEN, RUNTIME_ID, OLD, *([] if operation == "prepare" else [INSTANCE])]


@pytest.fixture
def bridge(monkeypatch):
    monkeypatch.setenv("AVIBE_DESKTOP_SHELL", "1")
    monkeypatch.setattr(authorization, "current_invocation_authority", lambda: None)
    monkeypatch.setattr(cli, "_cli_invocation_authority", lambda: None)
    monkeypatch.setattr(desktop_runtime, "desktop_caller_provenance", lambda: frozenset({RUNTIME_ID}))
    helper = Mock(return_value=(True, INSTANCE))
    monkeypatch.setattr(internal_client, "desktop_update_handoff_sync", helper, raising=False)
    return helper


@pytest.mark.parametrize("operation", ["prepare", "renew", "abort"])
@pytest.mark.parametrize("result,code", [(True, 0), (False, 3), (None, 4)])
def test_bridge_preserves_exact_operation_token_runtime_and_tristate(bridge, operation, result, code):
    bridge.return_value = result, INSTANCE if result is not None else None
    assert cli._desktop_update_drain(args(operation)) == code
    bridge.assert_called_once_with(
        operation, TOKEN, runtime_id=RUNTIME_ID, holder=OLD,
        instance=None if operation == "prepare" else INSTANCE, next_holder=None,
    )


@pytest.mark.parametrize("boundary", ["ambient", "represented", "not_shell", "foreign", "missing", "invalid_token", "invalid_op"])
def test_only_local_owned_launcher_can_reach_ipc(bridge, monkeypatch, boundary):
    argv = args()
    if boundary == "ambient":
        monkeypatch.setattr(authorization, "current_invocation_authority", lambda: object())
    elif boundary == "represented":
        monkeypatch.setattr(cli, "_cli_invocation_authority", lambda: object())
    elif boundary == "not_shell":
        monkeypatch.delenv("AVIBE_DESKTOP_SHELL")
    elif boundary == "foreign":
        monkeypatch.setattr(desktop_runtime, "desktop_caller_provenance", lambda: frozenset({"b" * 64}))
    elif boundary == "missing":
        argv.pop()
    elif boundary == "invalid_token":
        argv[1] = "not-a-token"
    else:
        argv[0] = "stop"
    assert cli._desktop_update_drain(argv) == 3
    bridge.assert_not_called()


def test_dispatch_uncertainty_is_refused_and_only_missing_support_is_unsupported(bridge, monkeypatch):
    bridge.side_effect = TimeoutError("possibly dispatched")
    assert cli._desktop_update_drain(args()) == 3
    monkeypatch.delattr(internal_client, "desktop_update_handoff_sync")
    assert cli._desktop_update_drain(args()) == 4


def test_actual_private_dispatch_never_builds_public_parser_or_runs_activation(bridge, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["vibe", "__desktop-update-drain", *args()])
    monkeypatch.setattr(cli, "build_parser", Mock(side_effect=AssertionError("public parser")))
    monkeypatch.setattr(cli, "cache_running_vibe_path", Mock(side_effect=AssertionError("activation")))
    with pytest.raises(SystemExit) as exit_info:
        cli._main()
    assert exit_info.value.code == 0
    bridge.assert_called_once_with("prepare", TOKEN, runtime_id=RUNTIME_ID, holder=OLD, instance=None, next_holder=None)
    assert capsys.readouterr() == (f"{INSTANCE}\n", "")


def test_a_lost_lease_requires_fresh_admission_on_the_same_controller(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    data = json.dumps({"runtime_id": RUNTIME_ID, "home": str(tmp_path), "token": TOKEN,
                       "successor_holder": NEW, "instance": INSTANCE, "issued_unix": int(time.time())})
    exchange = Mock(side_effect=[(False, INSTANCE), (True, INSTANCE)])
    monkeypatch.setattr(internal_client, "desktop_update_handoff_sync", exchange)
    replacement = cli._confirm_desktop_update_cut(data, RUNTIME_ID)
    assert replacement is not None and replacement[0] != TOKEN and replacement[1:] == (NEW, INSTANCE)
    assert [call.args for call in exchange.call_args_list] == [("renew", TOKEN), ("prepare", replacement[0])]
    assert all(call.kwargs["instance"] == INSTANCE for call in exchange.call_args_list)
    exchange.reset_mock(side_effect=True)
    exchange.return_value = False, None  # Discovery now names another incarnation.
    with pytest.raises(ValueError, match="different Controller incarnation"):
        cli._confirm_desktop_update_cut(data, RUNTIME_ID)
    assert exchange.call_count == 1


@pytest.mark.skipif(os.name != "posix", reason="real Unix controller IPC")
@pytest.mark.asyncio
async def test_desktop_bridge_transfers_over_real_private_ipc(isolated_state, tmp_path, monkeypatch):
    import asyncio

    import uvicorn

    from core.control_ipc import PosixUnixSocketHost
    from core.internal_server import create_app
    from storage.db import create_sqlite_engine
    from tests.hang_guard import until
    from tests.test_internal_server import _build_controller_double

    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", RUNTIME_ID)
    controller = _build_controller_double()
    with tempfile.TemporaryDirectory() as root:
        host = PosixUnixSocketHost(Path(root) / "s")
        monkeypatch.setenv("VIBE_INTERNAL_DISPATCH_SOCKET", str(host.socket_path))
        bound = host.bind()
        host.publish(bound)
        app = create_app(controller, instance_id=host.instance_id, bearer_token=host.bearer_token)
        manager = controller.session_turns
        manager._engine = create_sqlite_engine()
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False, lifespan="off"))
        serving = asyncio.create_task(server.serve(sockets=[bound.listener]))

        async def exchange(operation, holder, **kw):
            return await asyncio.to_thread(
                internal_client.desktop_update_handoff_sync, operation, TOKEN, runtime_id=RUNTIME_ID, holder=holder, **kw,
            )

        try:
            await until(lambda: server.started, "private Controller to bind")
            assert await exchange("prepare", OLD) == (True, host.instance_id)
            assert await exchange("renew", OLD, instance="9" * 32) == (False, None)
            assert await exchange("renew", OLD, instance=host.instance_id, next_holder=NEW) == (True, host.instance_id)
            assert await exchange("abort", OLD, instance=host.instance_id) == (False, host.instance_id)
            assert await exchange("abort", NEW, instance=host.instance_id) == (True, host.instance_id)
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, 4)
            host.cleanup(bound)
            manager._engine.dispose()


@pytest.mark.asyncio
async def test_desktop_update_transfer_holds_the_same_fence_and_rejects_stale_owners(isolated_state, tmp_path, monkeypatch):
    """MESSAGE-DELIVERY-359: the same live fence spans both installer handoffs."""
    from core.internal_server import create_app
    from core.session_turns import DeliveryRequest
    from storage import message_deliveries
    from storage.db import create_sqlite_engine
    from tests.hang_guard import until
    from tests.test_internal_server import _build_controller_double
    from tests.test_ui_session_stream import _make_session

    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", RUNTIME_ID)
    _, sid = _make_session(tmp_path)
    controller = _build_controller_double()
    app = create_app(controller, instance_id=INSTANCE, bearer_token="private-control")
    manager = controller.session_turns
    manager._engine = create_sqlite_engine()
    manager.MANAGED_RESTART_GRACE = 0
    manager.MANAGED_RESTART_PROOF_TIMEOUT = 0
    manager.MANAGED_RESTART_HANDOFF_LEASE = 0.5
    path = "/internal/restart/desktop-update"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        body = {"token": TOKEN, "expected_runtime_id": RUNTIME_ID, "expected_instance": INSTANCE}
        auth = {"Authorization": "Bearer private-control"}

        async def call(operation, holder, **kw):
            return await client.post(path, headers=auth, json={**body, "operation": operation, "holder": holder, **kw})

        assert (await client.post(path, json={**body, "operation": "prepare", "holder": OLD})).status_code == 401
        assert (await call("prepare", OLD, expected_instance="2" * 32)).status_code == 409
        assert (await call("prepare", OLD, expected_runtime_id="b" * 64)).status_code == 409
        assert (await call("renew", OLD)).json() == {"ok": False}
        assert (await call("prepare", OLD)).json() == {"ok": True}
        initial = manager._managed_restart
        assert initial is not None
        epoch = manager._managed_restart_epoch
        try:
            assert (await call("renew", OLD, next_holder=WORKER)).json() == {"ok": True}
            assert (await call("abort", OLD)).json() == {"ok": False}
            assert (await call("renew", OLD)).json() == {"ok": False}
            message = await manager.deliver(DeliveryRequest(session_id=sid, priority="p3", content="during install"))
            assert message.state == "queued"
            assert (await call("renew", WORKER, next_holder=NEW)).json() == {"ok": True}
            assert manager._managed_restart is initial and manager._managed_restart_epoch == epoch
            assert (await call("abort", WORKER)).json() == {"ok": False}
            assert (await call("renew", NEW)).json() == {"ok": True}
            with manager._engine.connect() as conn:
                assert message_deliveries.get_delivery(conn, message.delivery_id)["state"] == "queued"
            # Crash: no explicit abort and no further renewals. A stale holder
            # cannot recreate the admission fence or discard the queued input.
            await until(lambda: manager._managed_restart is None, "abandoned Desktop lease to expire")
            assert (await call("renew", NEW)).json() == {"ok": False}
        finally:
            await manager.abort_desktop_update_handoff(TOKEN, NEW)
            manager._engine.dispose()
