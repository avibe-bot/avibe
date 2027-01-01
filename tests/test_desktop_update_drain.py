"""The Desktop-only launcher bridge never resolves a remote or represented caller."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from tests.test_ui_session_stream import isolated_state  # noqa: F401
from vibe import authorization, cli, desktop_runtime, internal_client, runtime
from vibe.internal_client import DesktopUpdateHandoffStatus as Status

RUNTIME_ID = "a" * 64
TOKEN = "da1ca40a-4214-420d-b1d8-58a2d00f1470"
OLD = "da1ca40a-4214-420d-b1d8-58a2d00f1471"
WORKER = "da1ca40a-4214-420d-b1d8-58a2d00f1472"
NEW = "da1ca40a-4214-420d-b1d8-58a2d00f1473"
INSTANCE = "1" * 32
OWNER = (101, "30.0")
OWNER_FIELDS = {"owner_pid": OWNER[0], "owner_start_token": OWNER[1]}


def args(operation="prepare"):
    return [operation, TOKEN, RUNTIME_ID, OLD, *([] if operation == "prepare" else [INSTANCE])]


@pytest.fixture
def bridge(monkeypatch):
    monkeypatch.setattr(runtime, "desktop_update_controller_owner", lambda _: OWNER)
    monkeypatch.setenv("AVIBE_DESKTOP_SHELL", "1")
    monkeypatch.setattr(authorization, "current_invocation_authority", lambda: None)
    monkeypatch.setattr(cli, "_cli_invocation_authority", lambda: None)
    monkeypatch.setattr(desktop_runtime, "desktop_caller_provenance", lambda: frozenset({RUNTIME_ID}))
    helper = Mock(return_value=(Status.CONFIRMED, INSTANCE))
    monkeypatch.setattr(internal_client, "desktop_update_handoff_sync", helper, raising=False)
    return helper


@pytest.mark.parametrize("operation", ["prepare", "renew", "abort"])
@pytest.mark.parametrize("result,code", [(Status.CONFIRMED, 0), (Status.REFUSED, 3), (Status.UNSUPPORTED, 4), (Status.UNCONFIRMED, 5)])
def test_bridge_preserves_exact_operation_token_runtime_and_tristate(bridge, operation, result, code):
    bridge.return_value = result, INSTANCE if result != Status.UNSUPPORTED else None
    assert cli._desktop_update_drain(args(operation)) == code
    bridge.assert_called_once_with(
        operation, TOKEN, runtime_id=RUNTIME_ID, holder=OLD,
        instance=None if operation == "prepare" else INSTANCE, next_holder=None,
    )


def test_identifying_the_predecessor_does_not_call_the_drain_endpoint(bridge, monkeypatch, capsys):
    monkeypatch.setattr(internal_client, "desktop_update_controller_instance_sync", lambda: INSTANCE)
    assert cli._desktop_update_drain(args("identify")[:-1]) == 0
    assert json.loads(capsys.readouterr().out) == {"instance": INSTANCE, **OWNER_FIELDS}
    bridge.assert_not_called()


def test_identifying_the_predecessor_retains_a_refusal_pin_if_the_owner_changes(bridge, monkeypatch, capsys):
    monkeypatch.setattr(internal_client, "desktop_update_controller_instance_sync", lambda: INSTANCE)
    monkeypatch.setattr(runtime, "desktop_update_controller_owner", Mock(side_effect=[OWNER, (202, "40.0")]))
    assert cli._desktop_update_drain(args("identify")[:-1]) == 5
    assert json.loads(capsys.readouterr().out) == {"instance": INSTANCE, **OWNER_FIELDS}
    bridge.assert_not_called()


def test_prepare_cannot_claim_grace_if_the_controller_process_changed(bridge, monkeypatch, capsys):
    owners = Mock(side_effect=[OWNER, (202, "40.0")])
    monkeypatch.setattr(runtime, "desktop_update_controller_owner", owners)
    assert cli._desktop_update_drain(args()) == 5
    assert json.loads(capsys.readouterr().out) == {"instance": INSTANCE, **OWNER_FIELDS}
    bridge.assert_called_once()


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
    assert cli._desktop_update_drain(args()) == 5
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
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"instance": INSTANCE, **OWNER_FIELDS}
    assert captured.err == ""


@pytest.mark.parametrize("status", [Status.CONFIRMED, Status.UNCONFIRMED])
def test_verified_windows_cut_prepares_once_and_withdraws_unconfirmed_grace(monkeypatch, status):
    data = {"runtime_id": RUNTIME_ID, "token": TOKEN, "successor_holder": NEW, "instance": INSTANCE,
            "issued_unix": int(time.time()), "lease_confirmed": False, "prepare_at_cut": True}
    exchange = Mock(return_value=(status, INSTANCE))
    monkeypatch.setattr(internal_client, "desktop_update_handoff_sync", exchange)
    monkeypatch.setattr(internal_client, "desktop_update_controller_instance_sync", lambda: INSTANCE)
    result = cli._confirm_desktop_update_cut(data, RUNTIME_ID)
    assert result == ((TOKEN, NEW, INSTANCE) if status == Status.CONFIRMED else None)
    assert [call.args for call in exchange.call_args_list] == (
        [("prepare", TOKEN)] if status == Status.CONFIRMED else [("prepare", TOKEN), ("abort", TOKEN)]
    )
    assert all(call.kwargs["instance"] == INSTANCE for call in exchange.call_args_list)


def test_a_lost_lease_requires_fresh_admission_on_the_same_controller(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    data = {"runtime_id": RUNTIME_ID, "home": str(tmp_path), "token": TOKEN,
            "lease_confirmed": True, "successor_holder": NEW, "instance": INSTANCE, "issued_unix": int(time.time())}
    exchange = Mock(side_effect=[(Status.REFUSED, INSTANCE), (Status.CONFIRMED, INSTANCE)])
    monkeypatch.setattr(internal_client, "desktop_update_handoff_sync", exchange)
    monkeypatch.setattr(internal_client, "desktop_update_controller_instance_sync", lambda: INSTANCE)
    replacement = cli._confirm_desktop_update_cut(data, RUNTIME_ID)
    assert replacement is not None and replacement[0] != TOKEN and replacement[1:] == (NEW, INSTANCE)
    assert [call.args for call in exchange.call_args_list] == [("renew", TOKEN), ("prepare", replacement[0])]
    assert all(call.kwargs["instance"] == INSTANCE for call in exchange.call_args_list)

    # The advertised instance can change after the snapshot but before renew.
    exchange.reset_mock(side_effect=True)
    exchange.return_value = Status.REFUSED, "2" * 32
    with pytest.raises(cli._DesktopUpdateOwnerChanged):
        cli._confirm_desktop_update_cut(data, RUNTIME_ID)
    exchange.assert_called_once()


@pytest.mark.parametrize("mode", ["refused", "no_endpoint", "expired", "identity_only", "probe_error", "replacement"])
def test_forward_cut_preserves_normal_scoped_stop_unless_controller_was_replaced(mode, monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setenv("AVIBE_DESKTOP_SHELL", "1")
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", "b" * 64)
    monkeypatch.setenv("AVIBE_DESKTOP_UPDATE_HANDOFF", json.dumps({
        "runtime_id": RUNTIME_ID, "home": str(tmp_path), "token": TOKEN, "lease_confirmed": mode != "identity_only",
        "successor_holder": NEW, "instance": INSTANCE,
        "issued_unix": int(time.time()) - (901 if mode == "expired" else 0), **OWNER_FIELDS,
    }))
    monkeypatch.setattr(runtime, "service_instance_lock_available", lambda **_: (True, None))
    monkeypatch.setattr(runtime, "process_start_token", lambda _: OWNER[1])
    monkeypatch.setattr(internal_client, "health_identity_sync", lambda: {"desktop_runtime_id": RUNTIME_ID})
    def instance():
        if mode == "probe_error":
            raise OSError("descriptor unreadable")
        return {"no_endpoint": None, "replacement": "2" * 32}.get(mode, INSTANCE)

    monkeypatch.setattr(internal_client, "desktop_update_controller_instance_sync", instance)
    exchange = Mock(return_value=(Status.REFUSED, INSTANCE))
    monkeypatch.setattr(internal_client, "desktop_update_handoff_sync", exchange)
    signalled = []

    def scoped_stop(runtime_id, *, before_signal):
        before_signal([SimpleNamespace(pid=OWNER[0], is_running=lambda: True)])
        signalled.append(runtime_id)
        return runtime.DesktopRuntimeStopResult()

    monkeypatch.setattr(runtime, "stop_desktop_runtime", scoped_stop)
    assert cli._handover_superseded_desktop_runtime(allowed=True) == (3 if mode == "replacement" else 0)
    assert signalled == ([] if mode == "replacement" else [RUNTIME_ID])
    assert ("not confirmed" in caplog.text) == (mode != "replacement")
    if mode == "refused":
        assert [call.args[0] for call in exchange.call_args_list] == ["renew", "prepare", "abort"]
        assert exchange.call_args.args[1] != TOKEN
    else:
        exchange.assert_not_called()


@pytest.mark.parametrize("late_cut", [False, True])
@pytest.mark.parametrize("owner", [(202, "40.0"), (101, "40.0"), OWNER])
def test_unpublished_replacement_is_not_signalled(monkeypatch, tmp_path, owner, late_cut):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setenv("AVIBE_DESKTOP_SHELL", "1")
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", "b" * 64)
    monkeypatch.setenv("AVIBE_DESKTOP_UPDATE_HANDOFF", json.dumps({
        "runtime_id": RUNTIME_ID, "home": str(tmp_path), "token": TOKEN, "lease_confirmed": not late_cut,
        "prepare_at_cut": late_cut,
        "successor_holder": NEW, "instance": INSTANCE, "issued_unix": int(time.time()), **OWNER_FIELDS,
    }))
    monkeypatch.setattr(internal_client, "health_identity_sync", lambda: None)
    monkeypatch.setattr(internal_client, "desktop_update_controller_instance_sync", lambda: None)
    monkeypatch.setattr(runtime, "desktop_provenance_refusal", lambda **_: None)
    # A replacement may enter the scan or take the lock after the scan.
    # The third case has the old handle but a new lock holder.
    lock_pid = 202 if owner != (101, "40.0") else 101
    monkeypatch.setattr(runtime, "service_instance_lock_available", lambda **_: (False, lock_pid))
    monkeypatch.setattr(runtime, "process_start_token", lambda _: owner[1])
    process = SimpleNamespace(pid=owner[0], is_running=lambda: True)
    handle = runtime._ScannedDesktopProcess(process, runtime.DesktopRuntimeProcess(owner[0], "service", "fixture"), False)
    monkeypatch.setattr(runtime, "_scan_desktop_runtime", lambda *_: [handle])
    exchange = Mock(side_effect=AssertionError("a replacement must not be drained"))
    monkeypatch.setattr(internal_client, "desktop_update_handoff_sync", exchange)
    signals = Mock(side_effect=AssertionError("a prepublication replacement must never be signalled"))
    monkeypatch.setattr(runtime, "_stop_desktop_processes", signals)
    assert cli._handover_superseded_desktop_runtime(allowed=True) == 3
    signals.assert_not_called()
    exchange.assert_not_called()


@pytest.mark.asyncio
async def test_replacement_holding_a_real_service_lock_before_publication_gets_no_signal(monkeypatch, tmp_path):
    import subprocess
    from contextlib import contextmanager

    import psutil

    from tests.hang_guard import until

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setenv("AVIBE_DESKTOP_SHELL", "1")
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", "b" * 64)
    monkeypatch.setenv("VIBE_INTERNAL_DISPATCH_SOCKET", str(tmp_path / "no-ipc"))
    child_env = {
        **os.environ,
        "AVIBE_DESKTOP_RUNTIME_ID": RUNTIME_ID,
        "PYTHONPATH": str(Path(cli.__file__).resolve().parents[1]),
        "PYTHONSAFEPATH": "1",
    }
    script = (
        "import pathlib, sys, time; from vibe import runtime; "
        "runtime.acquire_service_instance_lock(); pathlib.Path(sys.argv[1]).touch(); time.sleep(60)"
    )

    @contextmanager
    def lock_owner(label):
        ready = tmp_path / label
        child = subprocess.Popen([sys.executable, "-c", script, str(ready)], env=child_env)
        try:
            yield child, ready
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)

    with lock_owner("first") as (child, first):
        await until(lambda: first.exists() or child.poll() is not None, "first fixture owner")
        pin = runtime.desktop_update_controller_owner(RUNTIME_ID)
        assert pin == (child.pid, runtime.process_start_token(child.pid)) and pin[1]

    with lock_owner("replacement") as (child, second):
        await until(lambda: second.exists() or child.poll() is not None, "replacement fixture owner")
        assert runtime.desktop_update_controller_owner(RUNTIME_ID)[0] == child.pid
        assert internal_client.health_identity_sync() is None
        assert internal_client.desktop_update_controller_instance_sync() is None
        monkeypatch.setenv("AVIBE_DESKTOP_UPDATE_HANDOFF", json.dumps({
            "runtime_id": RUNTIME_ID, "home": str(tmp_path), "token": TOKEN, "lease_confirmed": True,
            "successor_holder": NEW, "instance": INSTANCE, "issued_unix": int(time.time()),
            "owner_pid": pin[0], "owner_start_token": pin[1],
        }))
        # This process holds the real lock but isn't a running Avibe service.
        # Supply its real handle as a service scan hit and fail on any signal.
        process = psutil.Process(child.pid)
        report = runtime.DesktopRuntimeProcess(child.pid, "service", "isolated fixture")
        monkeypatch.setattr(runtime, "_scan_desktop_runtime", lambda *_: [runtime._ScannedDesktopProcess(process, report, False)])
        signals = Mock(side_effect=AssertionError("must not signal the fixture replacement"))
        monkeypatch.setattr(runtime, "_stop_desktop_processes", signals)
        assert cli._handover_superseded_desktop_runtime(allowed=True) == 3
        signals.assert_not_called()
        assert child.poll() is None


@pytest.mark.skipif(os.name != "posix", reason="real Unix controller IPC")
def test_silent_controller_still_allows_a_proven_runtime_to_take_the_ordinary_cut(monkeypatch, capsys):
    from core.control_ipc import PosixUnixSocketHost
    with tempfile.TemporaryDirectory() as root:
        host = PosixUnixSocketHost(Path(root) / "s")
        bound = host.bind()
        host.publish(bound)
        try:
            # The socket really accepts connects, but no server answers them.
            monkeypatch.setenv("VIBE_INTERNAL_DISPATCH_SOCKET", str(host.socket_path))
            monkeypatch.setenv("AVIBE_HOME", root)
            monkeypatch.setenv("AVIBE_DESKTOP_SHELL", "1")
            monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", "b" * 64)
            monkeypatch.setattr(internal_client, "_DESKTOP_UPDATE_PREPARE_TIMEOUT", 0.05)
            monkeypatch.setattr(authorization, "current_invocation_authority", lambda: None)
            monkeypatch.setattr(cli, "_cli_invocation_authority", lambda: None)
            monkeypatch.setattr(desktop_runtime, "desktop_caller_provenance", lambda: frozenset({RUNTIME_ID}))
            monkeypatch.setattr(runtime, "desktop_update_controller_owner", lambda _: OWNER)
            monkeypatch.setattr(runtime, "service_instance_lock_available", lambda **_: (True, None))
            monkeypatch.setattr(runtime, "process_start_token", lambda _: OWNER[1])
            assert cli._desktop_update_drain(args()) == 5
            assert json.loads(capsys.readouterr().out) == {"instance": host.instance_id, **OWNER_FIELDS}
            monkeypatch.setenv("AVIBE_DESKTOP_UPDATE_HANDOFF", json.dumps({
                "runtime_id": RUNTIME_ID, "home": root, "token": TOKEN, "lease_confirmed": False,
                "successor_holder": NEW, "instance": host.instance_id, "issued_unix": int(time.time()), **OWNER_FIELDS,
            }))
            signalled = []

            def prove_runtime(*, include_ui, runtime_ids):
                assert not include_ui and runtime_ids == {RUNTIME_ID}
                return None

            def scoped_stop(runtime_id, *, before_signal):
                before_signal([SimpleNamespace(pid=OWNER[0], is_running=lambda: True)])
                signalled.append(runtime_id)
                return runtime.DesktopRuntimeStopResult()

            monkeypatch.setattr(runtime, "desktop_provenance_refusal", prove_runtime)
            monkeypatch.setattr(runtime, "stop_desktop_runtime", scoped_stop)
            assert cli._handover_superseded_desktop_runtime(allowed=True) == 0
            assert signalled == [RUNTIME_ID]
        finally:
            host.cleanup(bound)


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
            assert await exchange("prepare", OLD) == (Status.CONFIRMED, host.instance_id)
            assert await exchange("renew", OLD, instance="9" * 32) == (Status.REFUSED, host.instance_id)
            assert await exchange("renew", OLD, instance=host.instance_id, next_holder=NEW) == (Status.CONFIRMED, host.instance_id)
            assert await exchange("abort", OLD, instance=host.instance_id) == (Status.REFUSED, host.instance_id)
            assert await exchange("abort", NEW, instance=host.instance_id) == (Status.CONFIRMED, host.instance_id)
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, 4)
            host.cleanup(bound)
            manager._engine.dispose()


@pytest.mark.asyncio
async def test_released_handoff_is_not_acknowledged_after_grace(monkeypatch):
    from core.session_turns import SessionTurnManager

    manager = SessionTurnManager()
    monkeypatch.setattr(manager, "_schedule_delivery_recovery_recheck", lambda **_: None)

    async def drain_completed_while_holder_withdrew(_deadline, _admissions, _handoff):
        assert await manager.abort_desktop_update_handoff(TOKEN, OLD)
        return True

    monkeypatch.setattr(manager, "_drain_for_managed_restart", drain_completed_while_holder_withdrew)
    assert not await manager.prepare_managed_restart(TOKEN, desktop_holder=OLD)
    assert manager._managed_restart is None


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
